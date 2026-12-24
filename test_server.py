import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import server


class ConfigTests(unittest.TestCase):
    def test_normalizes_mapping_config(self):
        apps = server._normalize_apps_config(
            {
                "apps": {
                    "demo": {
                        "cwd": "/tmp/demo",
                        "command": "npm run dev",
                        "window_match": "Demo",
                    }
                }
            }
        )

        self.assertEqual(apps["demo"]["name"], "demo")
        self.assertEqual(apps["demo"]["command"], "npm run dev")

    def test_rejects_missing_required_fields(self):
        with self.assertRaisesRegex(ValueError, "missing window_match"):
            server._normalize_apps_config(
                {"apps": {"demo": {"cwd": "/tmp/demo", "command": "npm run dev"}}}
            )


class LogSlicingTests(unittest.TestCase):
    def test_slices_file_from_byte_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "app.log"
            dest = Path(tmp) / "capture.log"
            source.write_text("before\n", encoding="utf-8")
            offset = source.stat().st_size
            source.write_text("before\nduring\nlater\n", encoding="utf-8")

            bytes_written = server._slice_file_by_offset(source, dest, offset)

            self.assertEqual(dest.read_text(encoding="utf-8"), "during\nlater\n")
            self.assertEqual(bytes_written, len("during\nlater\n"))

    def test_offset_beyond_current_size_treats_file_as_rotated(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "app.log"
            dest = Path(tmp) / "capture.log"
            source.write_text("new file after rotation\n", encoding="utf-8")

            bytes_written = server._slice_file_by_offset(source, dest, 10_000)

            self.assertEqual(dest.read_text(encoding="utf-8"), "new file after rotation\n")
            self.assertEqual(bytes_written, len("new file after rotation\n"))

    def test_timestamp_filtered_jsonl_accepts_iso_and_epoch(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "events.ndjson"
            dest = Path(tmp) / "filtered.ndjson"
            start = 1_700_000_000.0
            stop = start + 10
            source.write_text(
                "\n".join(
                    [
                        json.dumps({"timestamp": start - 1, "message": "before"}),
                        json.dumps({"ts": start + 1, "message": "during-epoch"}),
                        json.dumps({"time": "2023-11-14T22:13:25+00:00", "message": "during-iso"}),
                        "not json",
                        json.dumps({"timestamp": stop + 1, "message": "after"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            count = server._write_timestamp_filtered_jsonl(source, dest, start, stop)
            rows = [json.loads(line) for line in dest.read_text(encoding="utf-8").splitlines()]

            self.assertEqual(count, 2)
            self.assertEqual([row["message"] for row in rows], ["during-epoch", "during-iso"])


class ManifestAndPromptTests(unittest.TestCase):
    def test_empty_run_id_does_not_pick_stale_saved_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                stale = server._run_dir("20260101T000000Z-stale")
                stale.mkdir(parents=True)

                with self.assertRaises(FileNotFoundError):
                    server._resolve_run_id("")
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_rejects_path_traversal_run_id(self):
        with self.assertRaises(ValueError):
            server._resolve_run_id("../outside")

    def test_start_capture_refuses_terminal_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                manifest = {
                    "run_id": "20260101T000000Z_done",
                    "status": "analyzed",
                    "app": {"cwd": tmp, "command": "true", "window_match": "Test"},
                }
                server._save_manifest(manifest)

                result = server.start_capture("20260101T000000Z_done")

                self.assertIn("only prepared runs can start capture", result)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_stop_prepared_run_does_not_stop_obs(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                manifest = {
                    "run_id": "20260101T000000Z_prepared",
                    "status": "prepared",
                    "app": {"cwd": tmp, "command": "true", "window_match": "Test"},
                }
                server._save_manifest(manifest)

                result = server.stop_and_analyze("20260101T000000Z_prepared")

                self.assertIn("no recording has started", result)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_missing_generated_run_id_errors_instead_of_raw_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                result = server.stop_and_analyze("20260101T000000Z-missing")

                self.assertIn("was not found", result)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_manifest_round_trip_and_prompt_includes_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-test"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                scoped_log = logs_dir / "app.full.log.capture.log"
                scoped_log.write_text("visible bug log line\n", encoding="utf-8")
                context = run_dir / "context.md"
                context.write_text("working on a QA harness\n", encoding="utf-8")

                manifest = {
                    "run_id": run_id,
                    "status": "stopped",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "context_path": str(context),
                    "capture_start_epoch": time.time() - 1,
                    "capture_stop_epoch": time.time(),
                    "scoped_logs": [
                        {
                            "label": "app.full.log",
                            "path": str(scoped_log),
                            "mode": "byte_offset",
                        }
                    ],
                }
                server._save_manifest(manifest)
                loaded = server._load_manifest(run_id)
                prompt = server._build_evidence_prompt(loaded)

                self.assertEqual(loaded["run_id"], run_id)
                self.assertIn("working on a QA harness", prompt)
                self.assertIn("visible bug log line", prompt)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_analysis_failure_sets_failed_status_and_releases_active_session(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_fail"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("during capture\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("not real video", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", return_value="Gemini error: no key"):
                    result = server.stop_and_analyze(run_id)

                loaded = server._load_manifest(run_id)
                self.assertIn("witness query failed", result)
                self.assertEqual(loaded["status"], "analysis_failed")
                self.assertTrue(loaded["app_process_left_running"])
                self.assertNotIn(run_id, server._active_sessions)
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)

    def test_analysis_exception_sets_failed_status_and_releases_active_session(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_exception"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("during capture\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("not real video", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", side_effect=RuntimeError("gemini exploded")):
                    result = server.stop_and_analyze(run_id)

                loaded = server._load_manifest(run_id)
                self.assertIn("witness query failed", result)
                self.assertEqual(loaded["status"], "analysis_failed")
                self.assertIn("witness query failed", Path(loaded["analysis_path"]).read_text())
                self.assertNotIn(run_id, server._active_sessions)
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)


class WitnessTests(unittest.TestCase):
    def test_ask_witness_queries_gemini_with_previous_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-witness"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                report = run_dir / "witness-report.md"
                report.write_text("# Witness Report\n\nButton clicked at 0:12.\n", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "reported",
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "recording_path": str(run_dir / "recording.mov"),
                    "witness_report_path": str(report),
                }
                server._save_manifest(manifest)

                recording = run_dir / "recording.mov"
                recording.write_text("fake video", encoding="utf-8")
                with mock.patch.object(
                    server, "_query_witness", return_value="The button was gray at 0:12."
                ) as mock_query:
                    result = server.ask_witness("What color was the button at 0:12?", run_id=run_id)

                self.assertIn("The button was gray at 0:12.", result)
                self.assertIn("follow-up #1", result.split("\n")[0].lower())
                call_args = mock_query.call_args
                self.assertIn("What color was the button at 0:12?", call_args[0][1])
                self.assertIn("Button clicked at 0:12", call_args[0][1])

                followup_path = run_dir / "followups" / "followup-001.md"
                self.assertTrue(followup_path.exists())
                content = followup_path.read_text(encoding="utf-8")
                self.assertIn("What color was the button", content)
                self.assertIn("gray at 0:12", content)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_ask_witness_sequential_followups_numbered_correctly(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-seq"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                recording = run_dir / "recording.mov"
                recording.write_text("fake", encoding="utf-8")
                report = run_dir / "witness-report.md"
                report.write_text("# Report\n\nStuff.\n", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "reported",
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "recording_path": str(recording),
                    "witness_report_path": str(report),
                }
                server._save_manifest(manifest)

                with mock.patch.object(server, "_query_witness", return_value="Answer 1"):
                    server.ask_witness("Q1?", run_id=run_id)
                with mock.patch.object(server, "_query_witness", return_value="Answer 2"):
                    result = server.ask_witness("Q2?", run_id=run_id)

                self.assertIn("follow-up #2", result.lower())
                followups = sorted((run_dir / "followups").glob("followup-*.md"))
                self.assertEqual(len(followups), 2)
                self.assertEqual(followups[0].name, "followup-001.md")
                self.assertEqual(followups[1].name, "followup-002.md")
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_ask_witness_concurrent_followups_no_overwrite(self):
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-race"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                recording = run_dir / "recording.mov"
                recording.write_text("fake", encoding="utf-8")
                report = run_dir / "witness-report.md"
                report.write_text("# Report\n\nStuff.\n", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "reported",
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "recording_path": str(recording),
                    "witness_report_path": str(report),
                }
                server._save_manifest(manifest)

                call_counter = {"n": 0}
                counter_lock = threading.Lock()

                def fake_query(_ref, _prompt):
                    with counter_lock:
                        call_counter["n"] += 1
                        n = call_counter["n"]
                    return f"Answer {n}"

                with mock.patch.object(server, "_query_witness", side_effect=fake_query):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                        futures = [pool.submit(server.ask_witness, f"Q{i}?", run_id) for i in range(4)]
                        [f.result() for f in futures]

                followups = sorted((run_dir / "followups").glob("followup-*.md"))
                self.assertEqual(len(followups), 4)
                names = {f.name for f in followups}
                self.assertEqual(names, {"followup-001.md", "followup-002.md", "followup-003.md", "followup-004.md"})
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_ask_witness_finds_reported_run_after_stop_and_analyze(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-e2e"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("log\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("fake", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", return_value="## Transcript\nOK"):
                    server.stop_and_analyze(run_id)

                self.assertNotIn(run_id, server._active_sessions)

                with mock.patch.object(server, "_query_witness", return_value="Yes."):
                    result = server.ask_witness("Was there an error?")

                self.assertIn("Yes.", result)
                self.assertNotIn("Error", result.split("\n")[0])
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)

    def test_ask_witness_rejects_path_traversal_run_id(self):
        result = server.ask_witness("What happened?", run_id="../outside")
        self.assertIn("Error", result)
        self.assertNotIn("Traceback", result)

    def test_ask_witness_errors_without_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-noref"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                manifest = {
                    "run_id": run_id,
                    "status": "stopped",
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                }
                server._save_manifest(manifest)

                result = server.ask_witness("What happened?", run_id=run_id)
                self.assertIn("no recording file", result)
            finally:
                server.RUNS_DIR = original_runs_dir

    def test_stop_and_analyze_stores_file_ref_and_sets_reported(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_reported"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("log line\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("not real video", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", return_value="## Transcript\nUser said hello."):
                    result = server.stop_and_analyze(run_id)

                loaded = server._load_manifest(run_id)
                self.assertEqual(loaded["status"], "reported")
                self.assertIn("witness report ready", result)
                self.assertIn("ask_witness", result)
                self.assertIn("User said hello", result)
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)

    def test_stop_and_analyze_success_releases_active_session(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_release"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("log\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("fake", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", return_value="## Transcript\nOK"):
                    server.stop_and_analyze(run_id)

                self.assertNotIn(run_id, server._active_sessions)
                loaded = server._load_manifest(run_id)
                self.assertIn("app_process_left_running", loaded)
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)

    def test_stop_and_analyze_uses_inline_query(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_inline"
                run_dir = server._run_dir(run_id)
                logs_dir = run_dir / "logs"
                logs_dir.mkdir(parents=True)
                full_log = logs_dir / "app.full.log"
                full_log.write_text("log\n", encoding="utf-8")
                recording = run_dir / "obs.mov"
                recording.write_text("fake", encoding="utf-8")
                manifest = {
                    "run_id": run_id,
                    "status": "recording",
                    "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [{"label": "app.full.log", "path": str(full_log)}],
                    "log_offsets": {"app.full.log": 0},
                    "capture_start_epoch": time.time() - 1,
                    "obs_output_path": str(recording),
                }
                server._save_manifest(manifest)
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}

                inline_calls = []

                def track_inline(path, prompt):
                    inline_calls.append(path)
                    return "## Transcript\nInline OK"

                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_query_witness", side_effect=track_inline):
                    server.stop_and_analyze(run_id)

                self.assertEqual(len(inline_calls), 1)
                loaded = server._load_manifest(run_id)
                self.assertEqual(loaded["status"], "reported")
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)

    def test_witness_prompt_used_in_evidence_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z-prompt"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                manifest = {
                    "run_id": run_id,
                    "status": "stopped",
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "capture_start_epoch": time.time() - 1,
                    "capture_stop_epoch": time.time(),
                }
                server._save_manifest(manifest)
                prompt = server._build_evidence_prompt(manifest)
                self.assertIn("You are a witness", prompt)
                self.assertNotIn("Suggest likely root causes", prompt)
            finally:
                server.RUNS_DIR = original_runs_dir


class ObsReadinessTests(unittest.TestCase):
    def test_wait_for_obs_retries_until_ready(self):
        call_count = {"n": 0}

        class FakeObs:
            def get_version(self):
                call_count["n"] += 1
                if call_count["n"] < 3:
                    raise Exception("Request GetVersion returned code 207. OBS is not ready.")
                return mock.MagicMock(obs_version="32.0")

        fake = FakeObs()
        with mock.patch.object(server, "_get_obs", return_value=fake), \
             mock.patch.object(server, "_open_obs"):
            result = server._wait_for_obs(timeout_secs=5)

        self.assertEqual(result, fake)
        self.assertGreaterEqual(call_count["n"], 3)


class ObsCaptureTests(unittest.TestCase):
    def test_create_capture_source_recovers_from_already_exists(self):
        class FakeObs:
            def __init__(self):
                self.create_calls = 0
                self.settings_calls = 0

            def create_input(self, **kwargs):
                self.create_calls += 1
                raise Exception("Request CreateInput returned code 601. With message: A source already exists by that input name.")

            def set_input_settings(self, **kwargs):
                self.settings_calls += 1

        cl = FakeObs()
        warnings = []
        result = server._create_capture_source(cl, 12345, warnings)

        self.assertTrue(result)
        self.assertEqual(cl.settings_calls, 1)
        self.assertFalse(server._has_capture_source_failure(warnings))

    def test_create_capture_source_still_fails_on_other_errors(self):
        class FakeObs:
            def create_input(self, **kwargs):
                raise Exception("Request CreateInput returned code 500. Something else.")

        cl = FakeObs()
        warnings = []
        result = server._create_capture_source(cl, 12345, warnings)

        self.assertFalse(result)

    def test_fit_source_to_canvas_sets_bounds(self):
        class FakeVideoSettings:
            base_width = 1920
            base_height = 1080

        class FakeItems:
            scene_items = [
                {"sourceName": "VF Capture", "sceneItemId": 42},
            ]

        class FakeObs:
            def __init__(self):
                self.transform_calls = []

            def get_video_settings(self):
                return FakeVideoSettings()

            def get_scene_item_list(self, scene):
                return FakeItems()

            def set_scene_item_transform(self, scene, item_id, transform):
                self.transform_calls.append((scene, item_id, transform))

        cl = FakeObs()
        warnings = []
        server._fit_source_to_canvas(cl, "Video Feeder", "VF Capture", warnings)

        self.assertEqual(len(cl.transform_calls), 1)
        scene, item_id, transform = cl.transform_calls[0]
        self.assertEqual(scene, "Video Feeder")
        self.assertEqual(item_id, 42)
        self.assertEqual(transform["boundsType"], "OBS_BOUNDS_SCALE_INNER")
        self.assertEqual(transform["boundsWidth"], 1920.0)
        self.assertEqual(transform["boundsHeight"], 1080.0)

    def test_reuses_existing_source_when_window_matches(self):
        class FakeInputSettings:
            input_settings = {"window": 12345}

        class FakeObs:
            def __init__(self):
                self.removed = False
                self.created = False

            def get_input_settings(self, name):
                return FakeInputSettings()

            def remove_input(self, name):
                self.removed = True

            def create_input(self, **kwargs):
                self.created = True

            def create_scene(self, name):
                pass

            def set_current_program_scene(self, name):
                pass

            def get_video_settings(self):
                return None

            def get_input_list(self):
                return None

        cl = FakeObs()
        warnings = server._ensure_obs_capture(cl, 12345, manage_profile=False)

        self.assertFalse(cl.removed, "Should not remove source when window matches")
        self.assertFalse(cl.created, "Should not recreate source when window matches")

    def test_updates_existing_source_when_window_differs(self):
        class FakeInputSettings:
            input_settings = {"window": 99999}

        class FakeObs:
            def __init__(self):
                self.removed = False
                self.updated = False

            def get_input_settings(self, name):
                return FakeInputSettings()

            def set_input_settings(self, **kwargs):
                self.updated = True

            def remove_input(self, name):
                self.removed = True

            def create_input(self, **kwargs):
                pass

            def create_scene(self, name):
                pass

            def set_current_program_scene(self, name):
                pass

            def get_video_settings(self):
                return None

            def get_input_list(self):
                return None

        cl = FakeObs()
        warnings = server._ensure_obs_capture(cl, 12345, manage_profile=False)

        self.assertTrue(cl.updated, "Should update settings when window differs")
        self.assertFalse(cl.removed, "Should not remove source when updating")


class WindowMatchTests(unittest.TestCase):
    def test_find_window_prefers_owner_match_over_title_match(self):
        fake_windows = [
            {"id": 100, "owner": "Google Chrome", "title": "OrchidStudio/orchid PR #42", "width": 1200, "height": 800},
            {"id": 200, "owner": "orchid", "title": "ORCHID", "width": 1200, "height": 800},
        ]
        with mock.patch.object(server, "_list_window_dicts", return_value=fake_windows):
            result = server._find_window("orchid")

        self.assertEqual(result["id"], 200)
        self.assertEqual(result["owner"], "orchid")

    def test_find_window_falls_back_to_title_match(self):
        fake_windows = [
            {"id": 100, "owner": "Google Chrome", "title": "Orchid Docs", "width": 1200, "height": 800},
        ]
        with mock.patch.object(server, "_list_window_dicts", return_value=fake_windows):
            result = server._find_window("orchid")

        self.assertEqual(result["id"], 100)

    def test_find_window_skips_tiny_windows(self):
        fake_windows = [
            {"id": 100, "owner": "orchid", "title": "Window", "width": 66, "height": 20},
            {"id": 200, "owner": "orchid", "title": "ORCHID", "width": 1200, "height": 800},
        ]
        with mock.patch.object(server, "_list_window_dicts", return_value=fake_windows):
            result = server._find_window("orchid")

        self.assertEqual(result["id"], 200)

    def test_find_window_returns_none_when_no_match(self):
        fake_windows = [
            {"id": 100, "owner": "Firefox", "title": "Homepage", "width": 1200, "height": 800},
        ]
        with mock.patch.object(server, "_list_window_dicts", return_value=fake_windows):
            result = server._find_window("orchid")

        self.assertIsNone(result)


class LogPathTests(unittest.TestCase):
    def test_extra_logs_with_same_basename_get_unique_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_log = Path(tmp) / "app.full.log"
            extra1 = Path(tmp) / "subdir1" / "app.log"
            extra2 = Path(tmp) / "subdir2" / "app.log"
            extra1.parent.mkdir()
            extra2.parent.mkdir()

            app = {
                "cwd": tmp,
                "command": "true",
                "window_match": "Test",
                "extra_logs": [str(extra1), str(extra2)],
            }
            logs = server._configured_log_paths(app, app_log)
            labels = [e["label"] for e in logs]

            self.assertEqual(len(labels), len(set(labels)), f"Duplicate labels: {labels}")


class StartCaptureTests(unittest.TestCase):
    def test_start_capture_rejects_negative_max_seconds(self):
        result = server.start_capture("any", max_seconds=-5)
        self.assertIn("max_seconds must be positive", result)

    def test_start_capture_rejects_zero_max_seconds(self):
        result = server.start_capture("any", max_seconds=0)
        self.assertIn("max_seconds must be positive", result)


class AnalyzeBugTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(server, "WITNESS", "gemini")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_analyze_bug_image_handles_gemini_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "screenshot.png"
            img.write_bytes(b"\x89PNG\r\n")

            with mock.patch.object(server, "_get_gemini", return_value=(mock.MagicMock(), None)) as _, \
                 mock.patch("server.types") as mock_types:
                mock_types.Part.from_bytes.return_value = "fake_part"
                client = server._get_gemini()[0]
                client.models.generate_content.side_effect = RuntimeError("API down")
                with mock.patch.object(server, "_get_gemini", return_value=(client, None)):
                    result = server.analyze_bug(str(img))

            self.assertIn("Error", result)
            self.assertNotIn("Traceback", result)

    def test_analyze_bug_image_handles_none_response_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "screenshot.png"
            img.write_bytes(b"\x89PNG\r\n")

            with mock.patch.object(server, "_get_gemini") as mock_get:
                client = mock.MagicMock()
                client.models.generate_content.return_value.text = None
                mock_get.return_value = (client, None)
                with mock.patch("server.types") as mock_types:
                    mock_types.Part.from_bytes.return_value = "fake_part"
                    result = server.analyze_bug(str(img))

            self.assertIn("Error", result)


class CdpTests(unittest.TestCase):
    def test_runtime_console_api_called_is_captured(self):
        recorder = server.CdpRecorder("ws://example", Path("/tmp/unused.ndjson"))

        event = recorder._interesting_event(
            {"method": "Runtime.consoleAPICalled", "params": {"type": "log"}}
        )

        self.assertEqual(event["method"], "Runtime.consoleAPICalled")




def _codex_events(*items, usage=True):
    lines = [json.dumps({"type": "thread.started"})]
    for item in items:
        lines.append(json.dumps({"type": "item.completed", "item": item}))
    if usage:
        lines.append(json.dumps({"type": "turn.completed", "usage": {}}))
    return "\n".join(lines) + "\n"


_VIEW = {"type": "mcp_tool_call", "server": "codex_apps",
         "tool": "video_understanding.video_view", "status": "completed"}


def _msg(text):
    return {"type": "agent_message", "text": text}


class AstraWitnessTests(unittest.TestCase):
    def _run(self, stdout, returncode=0, suffix=".mp4"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        video = Path(tmp.name).resolve() / f"recording{suffix}"
        video.write_bytes(b"x")
        completed = mock.Mock(returncode=returncode, stdout=stdout, stderr="boom")
        with mock.patch.object(server, "_find_codex", return_value="/bin/codex"), \
             mock.patch.object(server.subprocess, "run", return_value=completed) as run:
            result = server._query_astra(video, "Describe it.")
        return result, run, video

    def test_returns_last_message_when_the_video_was_watched(self):
        out = _codex_events(_msg("Looking now."), _VIEW, _msg("## Timeline\nRed then green."))
        result, run, video = self._run(out)

        self.assertEqual(result, "## Timeline\nRed then green.")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:2], ["/bin/codex", "exec"])
        self.assertIn(server.ASTRA_MODEL, cmd)
        self.assertIn("daybreak=false", cmd)
        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
        prompt = run.call_args.kwargs["input"]
        self.assertIn(str(video), prompt)
        self.assertIn("Describe it.", prompt)

    def test_refuses_a_report_written_without_watching(self):
        result, _, _ = self._run(_codex_events(_msg("It probably shows a bug.")))

        self.assertTrue(server._is_analysis_error(result))
        self.assertIn("without watching", result)

    def test_failed_view_call_does_not_count_as_watching(self):
        failed = dict(_VIEW, status="failed")
        result, _, _ = self._run(_codex_events(failed, _msg("Report.")))

        self.assertTrue(server._is_analysis_error(result))

    def test_nonzero_exit_is_an_error(self):
        result, _, _ = self._run("Error: model unavailable\n", returncode=1)

        self.assertTrue(result.startswith("Astra error:"))
        self.assertIn("model unavailable", result)

    def test_no_final_message_is_an_error(self):
        result, _, _ = self._run(_codex_events(_VIEW))

        self.assertTrue(result.startswith("Astra error:"))

    def test_image_is_attached_and_needs_no_video_view(self):
        result, run, image = self._run(_codex_events(_msg("A gray button.")), suffix=".png")

        self.assertEqual(result, "A gray button.")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-i") + 1], str(image))
        self.assertTrue(cmd[cmd.index("-i") + 2].startswith("-C"))
        self.assertEqual(cmd[-1], "-")

    def test_missing_codex_is_an_error(self):
        with mock.patch.object(server, "_find_codex", return_value=None):
            result = server._query_astra(Path("/tmp/x.mp4"), "p")

        self.assertTrue(result.startswith("Astra error:"))
        self.assertIn("codex", result)

    def test_timeout_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "r.mp4"
            video.write_bytes(b"x")
            with mock.patch.object(server, "_find_codex", return_value="/bin/codex"), \
                 mock.patch.object(server.subprocess, "run",
                                   side_effect=server.subprocess.TimeoutExpired("codex", 5)):
                result = server._query_astra(video, "p")

        self.assertTrue(result.startswith("Astra error:"))
        self.assertIn("timed out", result)


class WitnessDispatchTests(unittest.TestCase):
    def test_astra_is_the_default_witness(self):
        self.assertEqual(server.WITNESS, "astra")

    def test_dispatches_to_the_chosen_witness(self):
        path = Path("/tmp/x.mp4")
        with mock.patch.object(server, "_query_astra", return_value="A") as astra, \
             mock.patch.object(server, "_query_gemini_inline", return_value="G") as gemini:
            with mock.patch.object(server, "WITNESS", "astra"):
                self.assertEqual(server._query_witness(path, "p"), "A")
            with mock.patch.object(server, "WITNESS", "gemini"):
                self.assertEqual(server._query_witness(path, "p"), "G")
        astra.assert_called_once_with(path, "p")
        gemini.assert_called_once_with(path, "p")

    def test_analyze_bug_uses_astra_without_a_gemini_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "bug.mp4"
            video.write_bytes(b"x")
            with mock.patch.object(server, "WITNESS", "astra"), \
                 mock.patch.object(server, "_get_gemini", return_value=(None, "GEMINI_API_KEY not set")), \
                 mock.patch.object(server, "_query_astra", return_value="Saw it.") as astra:
                result = server.analyze_bug(str(video))

        self.assertEqual(result, "Saw it.")
        astra.assert_called_once()

class RepairRecordingTests(unittest.TestCase):
    """OBS's fragmented mp4 can end on a broken audio packet, which a strict decoder rejects whole."""

    def _recording(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "recording.mp4"
        path.write_bytes(b"as-recorded")
        return path

    def test_replaces_the_recording_with_the_reencoded_file(self):
        path = self._recording()

        def fake_run(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"clean")
            return mock.Mock(returncode=0, stderr="")

        with mock.patch.object(server, "_find_ffmpeg", return_value="/bin/ffmpeg"), \
             mock.patch.object(server.subprocess, "run", side_effect=fake_run) as run:
            warning = server._repair_recording(path)

        self.assertIsNone(warning)
        self.assertEqual(path.read_bytes(), b"clean")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "aac")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_keeps_the_recording_when_ffmpeg_fails(self):
        path = self._recording()

        def fake_run(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"half")
            return mock.Mock(returncode=1, stderr="bad input")

        with mock.patch.object(server, "_find_ffmpeg", return_value="/bin/ffmpeg"), \
             mock.patch.object(server.subprocess, "run", side_effect=fake_run):
            warning = server._repair_recording(path)

        self.assertIn("bad input", warning)
        self.assertEqual(path.read_bytes(), b"as-recorded")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_keeps_the_recording_when_ffmpeg_is_missing(self):
        path = self._recording()

        with mock.patch.object(server, "_find_ffmpeg", return_value=None):
            warning = server._repair_recording(path)

        self.assertIn("ffmpeg", warning)
        self.assertEqual(path.read_bytes(), b"as-recorded")

    def test_stop_and_analyze_repairs_the_recording_before_the_witness_sees_it(self):
        class FakeProcess:
            def poll(self):
                return None

        class FakeObs:
            def remove_input(self, _name):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            original_runs_dir = server.RUNS_DIR
            original_sessions = dict(server._active_sessions)
            server.RUNS_DIR = Path(tmp)
            try:
                run_id = "20260101T000000Z_repair"
                run_dir = server._run_dir(run_id)
                run_dir.mkdir(parents=True)
                source = Path(tmp) / "obs-output.mp4"
                source.write_bytes(b"as-recorded")
                server._save_manifest({
                    "run_id": run_id, "status": "recording", "run_dir": str(run_dir),
                    "app": {"cwd": str(run_dir), "command": "true", "window_match": "Test"},
                    "logs": [], "log_offsets": {},
                    "capture_start_epoch": time.time() - 1, "obs_output_path": str(source),
                })
                server._active_sessions[run_id] = {"process": FakeProcess(), "status": "recording"}
                order = []
                with mock.patch.object(server, "_get_obs", return_value=FakeObs()), \
                     mock.patch.object(server, "_stop_obs_recording", return_value=str(source)), \
                     mock.patch.object(server, "_repair_recording",
                                       side_effect=lambda p: order.append("repair")) as repair, \
                     mock.patch.object(server, "_query_witness",
                                       side_effect=lambda p, q: order.append("witness") or "## Transcript\nOK"):
                    server.stop_and_analyze(run_id)

                repair.assert_called_once_with(run_dir / "recording.mp4")
                self.assertEqual(order, ["repair", "witness"])
            finally:
                server.RUNS_DIR = original_runs_dir
                server._active_sessions.clear()
                server._active_sessions.update(original_sessions)



class RecordingSettledTests(unittest.TestCase):
    """OBS returns from stop_record while it is still writing the file."""

    def _client(self, path, writes):
        class Status:
            def __init__(self, active):
                self.output_active = active

        class Client:
            polls = 0

            def get_record_status(inner):
                inner.polls += 1
                if writes:
                    with open(path, "ab") as fh:
                        fh.write(writes.pop(0))
                    return Status(True)
                return Status(False)

        return Client()

    def test_waits_until_obs_has_finished_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rec.mp4"
            path.write_bytes(b"a")
            cl = self._client(path, [b"b", b"c", b"d"])
            with mock.patch.object(server, "RECORDING_SETTLE_POLL_SECONDS", 0):
                settled = server._wait_for_recording_file(cl, path)
            self.assertTrue(settled)
            self.assertEqual(path.read_bytes(), b"abcd")

    def test_gives_up_after_the_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rec.mp4"
            path.write_bytes(b"a")
            cl = self._client(path, [b"x"] * 10000)
            with mock.patch.object(server, "RECORDING_SETTLE_POLL_SECONDS", 0):
                settled = server._wait_for_recording_file(cl, path, timeout_secs=0.05)
            self.assertFalse(settled)

    def test_client_without_status_falls_back_to_a_steady_file_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rec.mp4"
            path.write_bytes(b"a")
            with mock.patch.object(server, "RECORDING_SETTLE_POLL_SECONDS", 0):
                self.assertTrue(server._wait_for_recording_file(object(), path))

    def test_stop_waits_for_the_file_before_returning_its_path(self):
        calls = []

        class Result:
            output_path = "/tmp/vf-rec.mp4"

        class Client:
            def stop_record(self):
                calls.append("stop")
                return Result()

        with mock.patch.object(server, "_get_obs", return_value=Client()), \
             mock.patch.object(server, "_wait_for_recording_file",
                               side_effect=lambda cl, path: calls.append(("wait", str(path))) or True):
            manifest = {}
            out = server._stop_obs_recording(manifest)
        self.assertEqual(out, "/tmp/vf-rec.mp4")
        self.assertEqual(calls, ["stop", ("wait", "/tmp/vf-rec.mp4")])

    def test_stop_warns_when_the_file_never_settles(self):
        class Result:
            output_path = "/tmp/vf-rec.mp4"

        class Client:
            def stop_record(self):
                return Result()

        with mock.patch.object(server, "_get_obs", return_value=Client()), \
             mock.patch.object(server, "_wait_for_recording_file", return_value=False):
            manifest = {}
            server._stop_obs_recording(manifest)
        self.assertTrue(any("still writing" in w for w in manifest.get("warnings", [])))


class MissingSourceTests(unittest.TestCase):
    def test_first_run_does_not_warn_about_removing_a_source_that_is_not_there(self):
        class Client:
            def get_input_settings(self, _name):
                raise RuntimeError("code 600: No source was found")

            def remove_input(self, _name):
                raise RuntimeError("Request RemoveInput returned code 600")

        with mock.patch.object(server, "_create_capture_source", return_value=True), \
             mock.patch.object(server, "_fit_source_to_canvas"), \
             mock.patch.object(server, "_ensure_mic"):
            warnings = server._ensure_obs_capture(Client(), 42, None, manage_profile=False)
        self.assertEqual([w for w in warnings if "remove_input" in w], [])

if __name__ == "__main__":
    unittest.main()
