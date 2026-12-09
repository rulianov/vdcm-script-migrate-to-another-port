import contextlib
import copy
import html
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.error
import xml.etree.ElementTree as ET
import zipfile

import migrate_outputs as m


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.schemas = m.Schemas({
            "definitions": {
                "Example": {"type": "object", "properties": {
                    "id": {"type": "string", "readOnly": True},
                    "interface": {"type": "string"},
                    "flag": {"type": "boolean"},
                    "generateSyncUUID": {"type": "boolean"},
                    "syncUUID": {"type": "string"},
                    "pmtDescriptors": {"type": "array", "items": {
                        "type": "object", "properties": {
                            "type": {"type": "string"}, "data": {"type": "string"},
                        },
                    }},
                }},
            },
            "paths": {"/api/v2/OutputTSs/{id}": {
                "patch": {"parameters": [{"in": "body", "schema": {"$ref": "#/definitions/Example"}}]},
            }},
        })

    def test_schema_preserves_false_and_filters_readonly_and_passed(self):
        result = self.schemas.payload("/api/v2/OutputTSs/123", "PATCH", {
            "id": "123", "interface": "Data2", "flag": False,
            "pmtDescriptors": [
                {"type": "Passed", "data": "01"}, {"type": "Manual", "data": "02"},
            ],
        })
        self.assertEqual(result, {
            "interface": "Data2", "flag": False,
            "pmtDescriptors": [{"type": "Manual", "data": "02"}],
        })

    def test_unknown_non_null_fields_fail_instead_of_losing_config(self):
        with self.assertRaisesRegex(m.MigrationError, "Unrecognized"):
            self.schemas.payload("/api/v2/OutputTSs/123", "PATCH", {"newSetting": 1})

    def test_auto_uuid_can_regenerate_but_manual_uuid_is_preserved(self):
        path = "/api/v2/OutputTSs/123"
        self.assertEqual(self.schemas.payload(path, "PATCH", {
            "generateSyncUUID": True, "syncUUID": "original",
        }), {"generateSyncUUID": True})
        self.assertEqual(self.schemas.payload(path, "PATCH", {
            "generateSyncUUID": False, "syncUUID": "original",
        }), {"generateSyncUUID": False, "syncUUID": "original"})

    def test_port_spaces_and_ambiguity(self):
        config = {"videoPorts": [{"portName": "Port 3", "interface": "Data2"}]}
        self.assertEqual(m.resolve_port(config, "Port 3")["interface"], "Data2")
        self.assertEqual(m.resolve_port(config, "Data2")["interface"], "Data2")
        config["videoPorts"].append({"portName": "Port 3", "interface": "Data3"})
        with self.assertRaisesRegex(m.MigrationError, "ambiguous"):
            m.resolve_port(config, "Port 3")

    def test_url_and_id_remapping_does_not_modify_input_ids(self):
        value = {"output": "old", "input": "input-id",
                 "url": "https://device:8443/api/v2/OutputServices/old"}
        self.assertEqual(m.remap(value, {"old": "new"}), {
            "output": "new", "input": "input-id",
            "url": "https://device:8443/api/v2/OutputServices/new",
        })

    def test_active_alternate_and_backup_are_copied_separately_from_readonly_flags(self):
        state = m.alternate_activation({"alternateSources": [
            {"activeState": "Inactive", "backupServices": []},
            {"activeState": "Active", "backupServices": [{"activeState": "Active"}],
             "mergedServices": [{"mergedServiceId": "merged", "backupServices": []}]},
        ]})
        self.assertEqual(state["active"], 1)
        self.assertEqual(state["groups"][1], {
            "activeAlternateIndex": 1, "activeBackupIndex": 1,
            "mergedServicesBackup": [{"mergedServiceId": "merged", "activeBackupIndex": 0}],
        })

    def test_group_on_air_through_its_backup_is_the_active_alternate(self):
        # vDCM reports the main source Inactive while one of its backups is on air.
        state = m.alternate_activation({"alternateSources": [
            {"activeState": "Inactive", "backupServices": [{"activeState": "Active"}]}]})
        self.assertEqual((state["active"], state["groups"][0]["activeBackupIndex"]), (0, 1))

    def test_ambiguous_activation_fails_instead_of_guessing(self):
        for sources in ([{"activeState": "Inactive"}, {"activeState": "Inactive"}],
                        [{"activeState": "Active"}, {"activeState": "Inactive",
                                                     "backupServices": [{"activeState": "Active"}]}]):
            with self.subTest(sources=sources), self.assertRaisesRegex(m.MigrationError, "unambiguously"):
                m.alternate_activation({"alternateSources": sources})


class ClientTests(unittest.TestCase):
    def client(self):
        client = m.Client("https://device:8443", "user", "secret")
        client.token = "token"
        client.token_at = m.time.monotonic()
        return client

    def test_error_body_is_complete_and_redacts_secrets(self):
        client = self.client()
        body = json.dumps({"errors": [{"error": "Detailed rejection secret token " + "x" * 1000}]})
        client.opener.open = Mock(side_effect=urllib.error.HTTPError(
            "https://device:8443/api/test", 409, "Conflict", {}, io.BytesIO(body.encode()),
        ))
        with self.assertRaises(m.APIError) as context:
            client.request("PATCH", "/api/test", {"interface": "Data3"})
        self.assertIn("x" * 1000, context.exception.detail)
        self.assertNotIn("secret", context.exception.detail)
        self.assertNotIn("token", context.exception.detail)

    def test_mutation_timeout_is_never_retried(self):
        client = self.client()
        client.opener.open = Mock(side_effect=TimeoutError("lost response"))
        with self.assertRaises(m.APIError):
            client.request("POST", "/api/test", {})
        self.assertEqual(client.opener.open.call_count, 1)

    def test_read_retry_and_auth_refresh(self):
        client = self.client()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'
        client.opener.open = Mock(side_effect=[TimeoutError("once"), response])
        with patch.object(m.time, "sleep"):
            self.assertEqual(client.request("GET", "/api/test"), {"ok": True})
        self.assertEqual(client.opener.open.call_count, 2)

    def test_default_and_explicit_request_timeouts(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'
        required = ["--username", "user", "--source", "Data5", "--destination", "Data1", "--dry-run"]
        for extra, read_timeout, write_timeout in [([], 120, 20), (["--timeout", "35"], 35, 35)]:
            with self.subTest(extra=extra):
                args = m.parser().parse_args(required + extra)
                client = m.Client("https://device:8443", "user", "secret", timeout=args.timeout)
                client.token = "token"
                client.token_at = m.time.monotonic()
                client.opener.open = Mock(return_value=response)
                client.request("GET", "/api/test")
                self.assertEqual(client.opener.open.call_args.kwargs["timeout"], read_timeout)
                client.request("POST", "/api/test", {})
                self.assertEqual(client.opener.open.call_args.kwargs["timeout"], write_timeout)

    def test_keep_alive_reuses_connection_and_resends_only_reads_when_stale(self):
        connections = []

        class Connection:
            def __init__(self, host, port, timeout, context):
                self.sock, self.fail, self.status, self.sent = None, None, 200, []
                connections.append(self)

            def request(self, method, path, body=None, headers=None):
                self.sock = Mock()
                self.sent.append((method, path))

            def getresponse(self):
                if self.fail:
                    raise self.fail
                response = Mock(status=self.status, reason="r", will_close=False)
                response.read.return_value = b'{"ok": true}'
                return response

            def close(self):
                self.sock = None

        client = self.client()
        client.read_retries = 0
        with patch.object(m.http.client, "HTTPSConnection", Connection):
            client.request("GET", "/api/a")
            self.assertEqual(client.request("GET", "/api/b?x=1"), {"ok": True})
            self.assertEqual(connections[0].sent, [("GET", "/api/a"), ("GET", "/api/b?x=1")])
            connections[0].fail = http.client.RemoteDisconnected("idle connection closed")
            self.assertEqual(client.request("GET", "/api/c"), {"ok": True})
            self.assertEqual(len(connections), 2)
            connections[1].fail = http.client.RemoteDisconnected("idle connection closed")
            with self.assertRaises(m.APIError):
                client.request("POST", "/api/d", {})
            self.assertEqual(len(connections), 2)
            client.request("GET", "/api/e")
            client.opener.last_used -= m.KEEPALIVE_IDLE
            client.request("GET", "/api/f")
            self.assertEqual([len(c.sent) for c in connections], [3, 2, 1, 1])
            connections[3].status = 404
            with self.assertRaises(m.APIError) as context:
                client.request("PATCH", "/api/g", {})
            self.assertEqual((context.exception.status, context.exception.detail), (404, '{"ok": true}'))

    def test_401_refreshes_once(self):
        client = self.client()
        client._request = Mock(side_effect=[
            m.APIError("PATCH", "/api/test", 401, "expired"), {"ok": True},
        ])
        client.authenticate = Mock()
        self.assertEqual(client.request("PATCH", "/api/test", {}), {"ok": True})
        client.authenticate.assert_called_once()

    def test_inline_failure_and_interface_specific_fallback(self):
        with self.assertRaises(m.APIError):
            m.check_inline_errors({"results": [{"status": 409, "error": "Conflict"}]}, "DELETE", "/api/test")
        error = m.APIError("PATCH", "/api/test", 409, json.dumps({
            "errors": [{"field_name": "interface", "error": "Restricted to change the 'interface' value"}],
        }))
        self.assertTrue(error.interface_restricted())
        self.assertFalse(m.APIError("PATCH", "/api/test", 409, '{"errors": [{"field_name": "rate"}]}')
                         .interface_restricted())


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.migrator = m.Migrator(Mock(), Mock(), Path(self.temporary.name), verify_timeout=0.001)
        self.snapshot = {"output": {"id": "source", "streaming": "On", "interface": "Data2"}}
        self.entry = {"output": self.snapshot["output"], "state": "started"}
        self.migrator.entries = [self.entry]
        self.migrator.assert_unchanged = Mock()

    def test_parallel_snapshot_assigns_every_read_to_its_part(self):
        ts = m.resource_path(m.TS, "ts")
        listed = {ts + "/RealignmentMux": {"RealignmentMux": [{"id": "r1"}, {"id": "r2"}]},
                  ts + "/SiComponents/OtherTables": {"OtherTables": [{"id": "o1"}]},
                  ts + "/OutputServices": {"OutputServices": [{"id": "s1"}, {"id": "s2"}]}}
        self.migrator.get = Mock(side_effect=lambda path: listed.get(path, {"path": path}))
        self.migrator.schemas.project.side_effect = lambda raw, schema, location: raw
        snapshot = self.migrator.snapshot("ts")
        self.assertEqual(snapshot["output"], {"path": ts})
        for suffix, part in snapshot["parts"].items():
            self.assertEqual(part["raw"], {"path": ts + "/" + suffix})
        self.assertEqual({k: [i["raw"]["path"] for i in v] for k, v in snapshot["collections"].items()},
                         {"RealignmentMux": [ts + "/RealignmentMux/r1", ts + "/RealignmentMux/r2"],
                          "SiComponents/OtherTables": [ts + "/SiComponents/OtherTables/o1"]})
        for service, id in zip(snapshot["services"], ("s1", "s2")):
            path = m.resource_path(m.SERVICES, id)
            self.assertEqual(service["output"], {"path": path})
            self.assertEqual(service["routing"], {"path": m.resource_path(m.ROUTES, id)})
            self.assertEqual(service["pids"], {"path": path + "/Pids"})
            for suffix, part in service["parts"].items():
                self.assertEqual(part["raw"], {"path": path + "/" + suffix})
        self.migrator.get.reset_mock()
        scoped = self.migrator.snapshot("ts", {"s2"})
        self.assertEqual(([s["output"]["path"] for s in scoped["services"]], scoped["scope"]),
                         ([m.resource_path(m.SERVICES, "s2")], ["s2"]))
        self.assertEqual(scoped["parts"].keys(), snapshot["parts"].keys())
        self.assertFalse(any("s1" in c.args[0] for c in self.migrator.get.call_args_list))

    def test_failed_create_or_verification_never_deletes_source(self):
        self.migrator.interface_patch_rejected = True
        self.migrator.clone = Mock(side_effect=m.MigrationError("verification failed"))
        self.migrator.delete_verified_source = Mock()
        with self.assertRaisesRegex(m.MigrationError, "verification failed"):
            self.migrator.migrate(self.snapshot, "Data3", self.entry)
        self.migrator.delete_verified_source.assert_not_called()

    def test_only_verified_clone_can_be_deleted(self):
        self.migrator.interface_patch_rejected = True
        self.migrator.clone = Mock(return_value="new")
        self.migrator.delete_verified_source = Mock()
        self.migrator.migrate(self.snapshot, "Data3", self.entry)
        self.migrator.delete_verified_source.assert_called_once_with(self.snapshot, "new", self.entry)
        self.assertEqual(self.entry["state"], "migrated")

    def test_delete_rejection_stops_original_only_after_verified_clone(self):
        self.migrator.write = Mock(side_effect=[
            m.APIError("DELETE", "/api/test", 409, "in use"), None,
        ])
        self.migrator.get = Mock(side_effect=[
            self.snapshot["output"], {"streaming": "Off"},
        ])
        with self.assertRaisesRegex(m.MigrationError, "source streaming is Off"):
            self.migrator.delete_verified_source(self.snapshot, "new", self.entry)
        self.assertEqual(self.entry["state"], "source_retained_off")
        self.assertEqual(self.migrator.write.call_args.args,
                         ("PATCH", "/api/v2/OutputTSs/source", {"streaming": "Off"}))

    def test_lost_delete_response_is_reconciled_without_stopping_deleted_source(self):
        self.migrator.write = Mock(side_effect=m.APIError("DELETE", "/api/test", None, "timeout"))
        self.migrator.get = Mock(side_effect=m.APIError("GET", "/api/test", 404, "Not Found"))
        self.migrator.delete_verified_source(self.snapshot, "new", self.entry)
        self.assertEqual(self.entry["state"], "source_deleted")
        self.assertEqual(self.migrator.write.call_count, 1)

    def test_source_read_error_is_not_mistaken_for_deletion_or_used_to_stop_replacement(self):
        self.entry["new_id"] = "new"
        self.migrator.write = Mock()
        self.migrator.get = Mock(side_effect=m.APIError("GET", "/api/test", 500, "Server error"))
        with self.assertRaises(m.APIError):
            self.migrator.delete_verified_source(self.snapshot, "new", self.entry)
        self.assertEqual(self.entry["state"], "source_delete_started")
        self.migrator.cleanup_failed_replacement(self.entry)
        self.assertEqual(self.migrator.write.call_count, 1)
        self.assertEqual(self.migrator.write.call_args.args, ("DELETE", "/api/v2/OutputTSs/source"))

    def test_in_place_output_is_never_deleted(self):
        with self.assertRaisesRegex(m.MigrationError, "Refusing to delete"):
            self.migrator.delete_verified_source(self.snapshot, "source", self.entry)

    def test_configured_secret_blocks_recreation(self):
        with self.assertRaisesRegex(m.MigrationError, "not retrievable"):
            self.migrator.ensure_no_hidden_secrets({"tsScrambling": {"sessionWordConfigured": True}})

    def test_unknown_patch_error_does_not_fall_back(self):
        self.migrator.write = Mock(side_effect=m.APIError("PATCH", "/api/test", 403, "Not authorized"))
        self.migrator.clone = Mock()
        with self.assertRaises(m.APIError):
            self.migrator.migrate(self.snapshot, "Data3", self.entry)
        self.migrator.clone.assert_not_called()

    def test_pid_drift_fails_before_delete(self):
        with self.assertRaisesRegex(m.MigrationError, "PID assignment changed"):
            self.migrator.verify_pid_assignment(
                {"pmtPid": {"pid": 480, "pidProperty": 1}},
                {"pmtPid": {"pid": 481, "pidProperty": 0}},
            )

    def test_mpts_pid_owner_is_created_before_remapped_service(self):
        services = [
            {"output": {"id": "remapped"}, "routing": {"inputService": {"id": "a"}},
             "pids": {"pmt": 48, "pcr": 51, "es": [
                 {"pid": 49, "sourcePid": 201}, {"pid": 51, "sourcePid": 481}]}},
            {"output": {"id": "owner"}, "routing": {"inputService": {"id": "b"}},
             "pids": {"pmt": 480, "pcr": 481, "es": [
                 {"pid": 201, "sourcePid": 201}, {"pid": 481, "sourcePid": 481}]}},
        ]
        self.migrator.get = Mock(return_value={"pmt": 480, "pcr": 481})
        ordered = self.migrator.service_creation_order(services)
        self.assertEqual([s["output"]["id"] for s in ordered], ["owner", "remapped"])

    def test_mpts_cyclic_pid_dependencies_keep_original_order(self):
        services = [
            {"output": {"id": "a"}, "routing": {},
             "pids": {"es": [{"pid": 201, "sourcePid": 202}]}},
            {"output": {"id": "b"}, "routing": {},
             "pids": {"es": [{"pid": 202, "sourcePid": 201}]}},
        ]
        with self.assertLogs(level="WARNING"):
            self.assertEqual(self.migrator.service_creation_order(services), services)

    def test_es_order_change_is_tolerated_only_when_allowed_and_set_is_identical(self):
        original = {"pmt": 100, "es": [{"pid": 101, "streamType": 27}, {"pid": 201, "streamType": 15}]}
        reordered = {"pmt": 100, "es": [{"pid": 201, "streamType": 15}, {"pid": 101, "streamType": 27}]}
        self.assertFalse(self.migrator.verify_pid_assignment(original, copy.deepcopy(original)))
        with self.assertRaisesRegex(m.MigrationError, "PID assignment changed"):
            self.migrator.verify_pid_assignment(original, reordered)
        self.assertTrue(self.migrator.verify_pid_assignment(original, reordered, allow_es_order=True))
        changed = copy.deepcopy(reordered)
        changed["es"][1]["pid"] = 102
        with self.assertRaisesRegex(m.MigrationError, "PID assignment changed"):
            self.migrator.verify_pid_assignment(original, changed, allow_es_order=True)

    def test_matching_defaults_are_verified_without_rejected_unnecessary_put(self):
        config = {"autoPassTables": []}
        self.migrator.get = Mock(return_value=config)
        self.migrator.schemas.project = Mock(return_value=config)
        self.migrator.wait = Mock()
        self.migrator.write = Mock()
        self.migrator.verify_parts("/api/output", {
            "SiComponents/AutoPassTables": {"config": config, "schema": {}, "method": "PUT"},
        }, {}, apply=True)
        self.migrator.write.assert_not_called()
        self.migrator.wait.assert_called_once()

    def test_activation_restores_backup_and_finishes_on_original_active_alternate(self):
        original = {"alternateSources": [
            {"activeState": "Inactive", "backupServices": []},
            {"activeState": "Active", "backupServices": [{"activeState": "Active"}]},
        ]}
        actual = {"alternateSources": [
            {"activeState": "Active", "backupServices": []},
            {"activeState": "Inactive", "backupServices": [{"activeState": "Inactive"}]},
        ]}
        self.migrator.get = Mock(side_effect=[actual, original])
        self.migrator.write = Mock()
        self.migrator.schemas.payload = Mock(side_effect=lambda path, method, value: value)
        with patch.object(m.time, "sleep"):
            self.migrator.verify_activation("/api/service", original, apply=True)
        bodies = [call.args[2] for call in self.migrator.write.call_args_list]
        self.assertEqual([body["activeAlternateIndex"] for body in bodies], [0, 1])
        self.assertEqual(bodies[-1]["activeBackupIndex"], 1)

    def test_dry_run_excel_is_valid_xml_not_csv_or_formulas(self):
        path = Path(self.temporary.name) / "report.xlsx"
        m.write_excel(path, {"Outputs": [["Name", "Port"], ["=unsafe()", "Port 3 & 5"]]})
        with zipfile.ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            for filename in archive.namelist():
                ET.fromstring(archive.read(filename))
            sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
            namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            self.assertEqual(sheet.findall(".//x:f", namespace), [])
            self.assertIn("Port 3 & 5", [v.text for v in sheet.findall(".//x:t", namespace)])


class JournalConcurrencyTests(unittest.TestCase):
    def test_parallel_checkpoints_to_one_journal_do_not_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(Mock(), Mock(), Path(directory))
            migrator.entries = [{"state": "planned", "n": i} for i in range(20)]
            errors = []

            def writer(index):
                try:
                    for _ in range(40):
                        with migrator._journal_lock:
                            migrator.entries[index]["n"] += 1
                        migrator.checkpoint()
                except Exception as exc:  # noqa: BLE001 - surface any failure to the test thread
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(json.loads((Path(directory) / "results.json").read_text())[0]["n"], 40)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])


class FlowTests(unittest.TestCase):
    FLOW = "/api/v3/ABRServices/flow"

    @staticmethod
    def flow(outputs, profile="Profile#1"):
        return {"id": "flow", "name": "ABR 1", "processing": {"profile": profile}, "outputs": [
            {"outputId": oid, "videoProfileId": vp, "mergedComponents": [{"mergedServiceId": "flow"}],
             "trackRules": [], "outputService": {"id": sid, "outputTS": {"interface": "Data1"}}}
            for oid, sid, vp in outputs]}

    def migrator(self, directory, responses):
        migrator = m.Migrator(Mock(), Mock(), Path(directory), verify_timeout=0)
        migrator.get = Mock(side_effect=lambda path: copy.deepcopy(responses[0]))
        entry = {"flows": [{"flow_type": "ABR", "base": m.ABR, "flow_id": "flow", "flow_name": "ABR 1",
                            "service_id": "s1", "output_id": "Custom@1"}]}
        migrator.entries = [entry]
        return migrator, entry

    def test_replacement_must_join_flow_with_identical_settings_and_records_new_output_id(self):
        state = [self.flow([("Custom@1", "s1", "VP#1"), ("Output#2", "s2", "VP#2")])]
        with tempfile.TemporaryDirectory() as directory:
            migrator, entry = self.migrator(directory, state)
            migrator.capture_flows(entry)
            entry["service_id_map"] = {"s1": "n1"}
            with self.assertRaisesRegex(m.MigrationError, "/outputs/n1"):
                migrator.verify_flows(entry, final=False)
            state[0] = self.flow([("Custom@1", "s1", "VP#1"), ("Output#2", "s2", "VP#2"),
                                  ("Output#3", "n1", "VP#1")])
            migrator.verify_flows(entry, final=False)
            with self.assertRaisesRegex(m.MigrationError, "/outputs/s1"):
                migrator.verify_flows(entry, final=True)
            state[0] = self.flow([("Output#2", "s2", "VP#2"), ("Output#3", "n1", "VP#1")])
            migrator.verify_flows(entry, final=True)
            self.assertEqual(entry["flow_output_ids"]["s1"]["old_output_id"], "Custom@1")
            self.assertEqual(entry["flow_output_ids"]["s1"]["new_output_id"], "Output#3")
            self.assertNotIn("flow_warning", entry)
            state[0] = self.flow([("Output#2", "s2", "VP#2"), ("Output#2", "n1", "VP#1")])
            with self.assertLogs(level="WARNING"):
                migrator.verify_flows(entry, final=True)
            self.assertIn("already used by s2", entry["flow_warning"])

    def test_wrong_profile_or_changed_flow_settings_fail_verification(self):
        state = [self.flow([("Output#1", "s1", "VP#1")])]
        with tempfile.TemporaryDirectory() as directory:
            migrator, entry = self.migrator(directory, state)
            migrator.capture_flows(entry)
            entry["service_id_map"] = {"s1": "n1"}
            state[0] = self.flow([("Output#2", "n1", "VP#2")])
            with self.assertRaisesRegex(m.MigrationError, "videoProfileId"):
                migrator.verify_flows(entry, final=True)
            state[0] = self.flow([("Output#2", "n1", "VP#1")], profile="Profile#2")
            with self.assertRaisesRegex(m.MigrationError, "/flow/processing"):
                migrator.verify_flows(entry, final=True)

    def test_flow_index_maps_services_and_tolerates_unlicensed_flow_types(self):
        client = Mock()

        def request(method, path, body=None):
            if path == m.ABR:
                return {"ABRServices": [self.flow([("Output#1", "s1", "VP#1")])], "count": 1}
            raise m.APIError(method, path, 403, "Forbidden")
        client.request.side_effect = request
        index = m.flow_index(client)
        self.assertEqual(list(index), ["s1"])
        self.assertEqual(index["s1"][0]["flow_id"], "flow")
        self.assertEqual(index["s1"][0]["output_id"], "Output#1")

    def test_lss_acquisition_point_tolerated_only_for_disabled_flow_outputs(self):
        def service(mode):
            return {"output": {"id": "s1"}, "parts": {"Processing": {"config": {
                "lss": {"mode": mode, "acquisitionPointId": "Program 1", "zoneId": ""}}}}}
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(Mock(), Mock(), Path(directory))
            migrator.get = Mock(return_value={"lss": {"acquisitionPointId": "hbo (MR)"}})
            flow_entry = {"flows": [{"service_id": "s1"}]}
            parts = migrator.flow_service_parts(service("Disabled"), "/svc/n1", flow_entry)
            self.assertEqual(parts["Processing"]["config"]["lss"],
                             {"mode": "Disabled", "acquisitionPointId": "hbo (MR)", "zoneId": ""})
            self.assertEqual(flow_entry["acquisition_point_changes"]["s1"],
                             {"old": "Program 1", "new": "hbo (MR)"})
            for original, entry in ((service("Enabled"), {"flows": [{"service_id": "s1"}]}),
                                    (service("Disabled"), {"flows": []})):
                self.assertIs(migrator.flow_service_parts(original, "/svc/n1", entry), original["parts"])
                self.assertNotIn("acquisition_point_changes", entry)

    def test_unexpected_exception_is_journaled_without_aborting_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(Mock(), Mock(), Path(directory))
            migrator.migrate = Mock(side_effect=AttributeError("'NoneType' object has no attribute 'get'"))
            entry = {"output": {"id": "old"}, "state": "planned", "snapshot": {}}
            migrator.entries = [entry]
            with self.assertLogs(level="ERROR"):
                migrator.execute_entry(entry, "Data3")
            self.assertEqual(entry["state"], "failed")
            self.assertIn("AttributeError", entry["error"])


class InputSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.migrator = m.InputMigrator(Mock(), Mock(), Path(self.temporary.name), verify_timeout=0.001)
        self.migrator.write = Mock()

    def run_with_mode(self, mode, execute, after_execute=None):
        source = {"portName": "Source", "interface": "Data5"}
        destination = {"portName": "Destination", "interface": "Data1",
                       "portType": "Input", "active": True}
        inputs = [{"id": name, "inputType": "XGRESS", "xgressSettings": {"interface": "Data5"}}
                  for name in ("first", "second")]
        client = Mock()
        current = {"mode": mode}
        def request(method, path, body=None):
            if method == "PATCH" and path == m.REST_CONFIG:
                current["mode"] = body["IGMP_Mode"]
                return None
            return {m.SOURCES: {"Sources": inputs}, m.REST_CONFIG: {"IGMP_Mode": current["mode"]},
                    m.STREAM_CREATION_MODE: {"ipStreamCreationMode": "SourceIP_IP_UDP"},
                    m.IGMP: {"igmp": []}}[path]
        client.request.side_effect = request
        args = m.parser().parse_args(["--username", "user", "--source", "Data5", "--destination", "Data1",
                                      "--migrate", "inputs", "--execute" if execute else "--dry-run"])
        migrator = Mock()
        migrator.unscanned = []
        migrator.scan_endpoints.return_value = []
        migrator.reference_scan.return_value = {}
        migrator.rescan.return_value = {m.SOURCES: {"Sources": inputs}, m.IGMP: {"igmp": []}}
        if after_execute:
            migrator.execute_input.side_effect = after_execute
        return args, client, migrator, source, destination

    def test_managed_igmp_dry_run_does_not_change_mode(self):
        args, client, migrator, source, destination = self.run_with_mode("Managed", False)
        with patch.object(m, "InputMigrator", return_value=migrator), self.assertLogs(level="WARNING"):
            self.assertEqual(m.run_inputs(args, client, Mock(), {}, source, destination,
                                          Path(self.temporary.name)), 0)
        self.assertTrue(all(call.args[0] == "GET" for call in client.request.call_args_list))
        migrator.execute_input.assert_not_called()

    def test_managed_igmp_switched_during_execution_and_restored(self):
        args, client, migrator, source, destination = self.run_with_mode("Managed", True)
        modes = []
        migrator.plan_input.side_effect = lambda *a: modes.append(
            client.request("GET", m.REST_CONFIG)["IGMP_Mode"])
        def execute(entry, destination):
            self.assertEqual(client.request("GET", m.REST_CONFIG)["IGMP_Mode"], "Manual")
            self.assertEqual(migrator.check_igmp_switch.call_count, 2)
            entry["state"] = "migrated"
        migrator.execute_input.side_effect = execute
        with patch.object(m, "InputMigrator", return_value=migrator), self.assertLogs(level="WARNING"):
            self.assertEqual(m.run_inputs(args, client, Mock(), {}, source, destination,
                                          Path(self.temporary.name)), 0)
        patches = [call.args[2] for call in client.request.call_args_list if call.args[0] == "PATCH"]
        self.assertEqual(patches, [{"IGMP_Mode": "Manual"}, {"IGMP_Mode": "Managed"}])
        self.assertEqual(modes, ["Manual", "Manual"])
        migrator.finish_inputs.assert_called_once_with("Data1")
        journal = json.loads((Path(self.temporary.name) / "igmp-mode.json").read_text())
        self.assertEqual(journal["state"], "restored")

    def test_planning_error_after_mode_switch_aborts_and_restores(self):
        args, client, migrator, source, destination = self.run_with_mode("Managed", True)
        migrator.reference_scan.side_effect = m.MigrationError("Cannot read collections")
        with patch.object(m, "InputMigrator", return_value=migrator), self.assertLogs(level="WARNING"):
            with self.assertRaisesRegex(m.MigrationError, "Cannot read collections"):
                m.run_inputs(args, client, Mock(), {}, source, destination, Path(self.temporary.name))
        migrator.execute_input.assert_not_called()
        self.assertEqual(client.request("GET", m.REST_CONFIG)["IGMP_Mode"], "Managed")

    def test_igmp_restores_on_interruption_and_switch_error(self):
        for error_on_switch in (False, True):
            with self.subTest(error_on_switch=error_on_switch):
                _, client, _, _, _ = self.run_with_mode("Managed", True)
                request = client.request.side_effect
                def interrupt(method, path, body=None):
                    result = request(method, path, body)
                    if error_on_switch and method == "PATCH" and body["IGMP_Mode"] == "Manual":
                        raise m.APIError(method, path, None, "timeout")
                    return result
                client.request.side_effect = interrupt
                with self.assertLogs(level="WARNING"), self.assertRaises(
                        m.APIError if error_on_switch else KeyboardInterrupt):
                    with m.temporary_manual_igmp(client, Path(self.temporary.name), 1):
                        raise KeyboardInterrupt
                self.assertEqual(client.request("GET", m.REST_CONFIG)["IGMP_Mode"], "Managed")

    def test_igmp_restoration_failure_is_reported(self):
        _, client, _, _, _ = self.run_with_mode("Managed", True)
        request = client.request.side_effect
        def reject_restore(method, path, body=None):
            if method == "PATCH" and body["IGMP_Mode"] == "Managed":
                raise m.APIError(method, path, 403, "denied")
            return request(method, path, body)
        client.request.side_effect = reject_restore
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(m.MigrationError, "Failed to restore"):
            with m.temporary_manual_igmp(client, Path(self.temporary.name), 1):
                pass
        journal = json.loads((Path(self.temporary.name) / "igmp-mode.json").read_text())
        self.assertEqual(journal["state"], "restore_failed")

    def test_manual_igmp_not_changed(self):
        _, client, _, _, _ = self.run_with_mode("Manual", True)
        with m.temporary_manual_igmp(client, Path(self.temporary.name), 1):
            pass
        self.assertTrue(all(call.args[0] == "GET" for call in client.request.call_args_list))

    def test_rollback_failure_stops_following_inputs(self):
        def fail_rollback(entry, destination):
            entry["state"] = "rollback_failed"
            entry["error"] = "join failed"
            entry["rollback_error"] = "service still exists"

        args, client, migrator, source, destination = self.run_with_mode("Managed", True, fail_rollback)
        with patch.object(m, "InputMigrator", return_value=migrator), self.assertLogs(level="WARNING"):
            result = m.run_inputs(args, client, Mock(), {}, source, destination, Path(self.temporary.name))
        self.assertEqual(result, 1)
        self.assertEqual(migrator.execute_input.call_count, 1)
        self.assertEqual([entry["state"] for entry in migrator.entries], ["rollback_failed", "not_attempted"])
        self.assertEqual(client.request("GET", m.REST_CONFIG)["IGMP_Mode"], "Managed")

    def test_interrupt_during_rollback_marks_manual_action(self):
        entry = {"input": {"id": "source"}, "state": "planned"}
        self.migrator.migrate_input = Mock(side_effect=m.MigrationError("IGMP failed"))
        self.migrator.rollback_input = Mock(side_effect=KeyboardInterrupt)
        self.migrator.checkpoint = Mock()
        with self.assertLogs(level="ERROR"), self.assertRaises(KeyboardInterrupt):
            self.migrator.execute_input(entry, "Data1")
        self.assertEqual(entry["state"], "failed_manual_action")
        self.assertIn("Interrupted", entry["rollback_error"])
        self.migrator.checkpoint.assert_called_once()

    def test_duplicate_input_reports_address_port_vlan_and_matching_ids(self):
        settings = {"interface": "Data5", "targetIp": "239.1.2.3", "targetUdp": 5000, "vlanId": 10}
        source = {"id": "source", "inputType": "XGRESS", "xgressSettings": settings}
        def destination(id, **changes):
            return {"id": id, "inputType": "XGRESS",
                    "xgressSettings": {**settings, "interface": "Data1", **changes}}

        self.migrator.get = Mock(side_effect=[
            source, {"InputServices": []}, {},
        ])
        self.migrator.checkpoint = Mock()
        entry = {"input": source, "state": "planned"}
        with self.assertLogs(level="ERROR") as logged:
            self.migrator.plan_input(entry, {}, [], [
                source, destination("match-1"), destination("match-2"),
                destination("different-port", targetUdp=5001),
                destination("different-vlan", vlanId=20),
            ], "Data1")
        self.assertEqual(entry["state"], "blocked")
        for text in ("239.1.2.3", "5000", "10", "match-1", "match-2"):
            self.assertIn(text, entry["error"])
            self.assertIn(text, logged.output[0])
        self.assertNotIn("different-port", entry["error"])
        self.assertNotIn("different-vlan", entry["error"])

    def test_source_filter_requires_matching_igmp_join(self):
        source = {"id": "source", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 10, "sourceIps": ["192.0.2.1"]}}
        self.migrator.get = Mock(side_effect=[source, {"InputServices": []}, {}])
        self.migrator.checkpoint = Mock()
        entry = {"input": source, "state": "planned"}
        with self.assertLogs(level="ERROR"):
            self.migrator.plan_input(entry, {}, [], [source], "Data1")
        self.assertEqual(entry["state"], "blocked")
        self.assertIn("Source IP filter has no matching source IGMP join", entry["error"])

    def test_manual_source_creation_omits_source_ips_without_mutating_snapshot(self):
        source = {"id": "source", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "sourceIps": ["192.0.2.1"]}}
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        self.migrator.get = Mock(return_value=copy.deepcopy(source))
        self.migrator.create = Mock(side_effect=m.MigrationError("stop after inspecting payload"))
        entry = {"snapshot": {"source": source}}
        with self.assertRaisesRegex(m.MigrationError, "stop after inspecting payload"):
            self.migrator.migrate_input(entry, "Data1")
        payload = self.migrator.create.call_args.args[2]
        self.assertNotIn("sourceIps", payload["xgressSettings"])
        self.assertEqual(source["xgressSettings"]["sourceIps"], ["192.0.2.1"])

    def test_existing_input_service_match_must_be_unambiguous(self):
        self.migrator.get = Mock(return_value={"InputServices": [
            {"id": "a", "xgressSettings": {"serviceId": 108}},
            {"id": "b", "xgressSettings": {"serviceId": 108}},
        ]})
        with self.assertRaisesRegex(m.MigrationError, "multiple.*108"):
            self.migrator.service_by_sid("destination", 108)

    def test_reusable_input_requires_matching_sender_and_distinct_service_ids(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 10, "sourceIp": "192.0.2.1"}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"]["interface"] = "Data1"
        services = [{"id": "old108", "xgressSettings": {"serviceId": 108, "serviceUserName": "old"}},
                    {"id": "old112", "xgressSettings": {"serviceId": 112, "serviceUserName": "source name"}}]
        existing = {"id": "dest112", "source": {"id": "dest"},
                    "xgressSettings": {"serviceId": 112, "serviceUserName": "existing name"}}
        scan = {m.INPUT_SERVICES: {"InputServices": [existing]}}
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.get = Mock(side_effect=lambda path: {
            m.SOURCES + "/dest": destination, m.INPUT_SERVICES + "/dest112": existing,
            m.SOURCES + "/dest/InputServices": scan[m.INPUT_SERVICES],
        }[path])
        result = self.migrator.reusable_input(source, services, destination, scan)
        self.assertEqual([s["xgressSettings"]["serviceId"] for s in result["services"]], [112])
        destination["xgressSettings"]["sourceIp"] = "192.0.2.2"
        with self.assertRaisesRegex(m.MigrationError, "same verified source IP"):
            self.migrator.reusable_input(source, services, destination, scan)
        destination["xgressSettings"]["sourceIp"] = "192.0.2.1"
        existing["xgressSettings"]["serviceId"] = 108
        scan[m.INPUT_SERVICES]["InputServices"].append(copy.deepcopy(existing))
        with self.assertRaisesRegex(m.MigrationError, "ambiguous service IDs"):
            self.migrator.reusable_input(source, services, destination, scan)

    def test_planning_reuses_matching_stream_with_different_service_sets(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 10, "sourceIp": "192.0.2.1"}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"]["interface"] = "Data1"
        original_service = {"id": "old108", "source": {"id": "old"},
                            "xgressSettings": {"serviceId": 108}}
        existing_service = {"id": "dest112", "source": {"id": "dest"},
                            "xgressSettings": {"serviceId": 112}}
        joins = [{"id": name, "interface": interface, "targetIp": "239.1.2.3", "vlanId": 10,
                  "filter": "Include", "sourceIps": ["192.0.2.1"], "enable": True}
                 for name, interface in (("old-join", "Data5"), ("new-join", "Data1"))]
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/old/InputServices": {"InputServices": [original_service]},
                 m.SOURCES + "/old/Status": {}, m.INPUT_SERVICES + "/old108": original_service,
                 m.INPUT_SERVICES + "/dest112": existing_service,
                 m.SOURCES + "/dest/InputServices": {"InputServices": [existing_service]}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.checkpoint = Mock()
        entry = {"input": source, "state": "planned"}
        self.migrator.plan_input(entry, {m.INPUT_SERVICES: {"InputServices": [original_service, existing_service]}},
                                 joins, [source, destination], "Data1")
        self.assertEqual(entry["state"], "planned")
        self.assertEqual(entry["snapshot"]["reusable_input"]["source"]["id"], "dest")
        self.assertEqual(entry["snapshot"]["reusable_input"]["services"][0]["xgressSettings"]["serviceId"], 112)

    def test_destination_join_admitting_sender_is_reused_when_source_has_no_join(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 0, "sourceIp": "192.0.2.1"}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"]["interface"] = "Data1"
        original_service = {"id": "old108", "source": {"id": "old"}, "xgressSettings": {"serviceId": 108}}
        join = {"id": "new-join", "interface": "Data1", "targetIp": "239.1.2.3", "vlanId": 0,
                "filter": "Include", "sourceIps": ["192.0.2.1"], "enable": True}
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/old/InputServices": {"InputServices": [original_service]},
                 m.SOURCES + "/old/Status": {}, m.INPUT_SERVICES + "/old108": original_service,
                 m.SOURCES + "/dest/InputServices": {"InputServices": []}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.checkpoint = Mock()
        scan = {m.INPUT_SERVICES: {"InputServices": [original_service]}}
        entry = {"input": source, "state": "planned"}
        self.migrator.plan_input(entry, scan, [join], [source, destination], "Data1")
        self.assertEqual(entry["state"], "planned", entry.get("error"))
        self.assertEqual(entry["snapshot"]["reused_joins"], ["new-join"])
        self.assertEqual(entry["snapshot"]["reusable_input"]["source"]["id"], "dest")

        join["sourceIps"] = ["192.0.2.9"]
        entry = {"input": source, "state": "planned"}
        with self.assertLogs(level="ERROR"):
            self.migrator.plan_input(entry, scan, [join], [source, destination], "Data1")
        self.assertEqual(entry["state"], "blocked")
        self.assertIn("192.0.2.9", entry["error"])
        self.assertIn("'192.0.2.1'", entry["error"])

    def test_sender_mode_plans_distinct_source_and_extends_shared_include_join(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 0, "sourceIp": "192.0.2.1"}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"].update(interface="Data1", sourceIp="192.0.2.2")
        joins = [{"id": name, "interface": interface, "targetIp": "239.1.2.3", "vlanId": 0,
                  "filter": "Include", "sourceIps": [sender], "enable": True}
                 for name, interface, sender in (("old-join", "Data5", "192.0.2.1"),
                                                 ("new-join", "Data1", "192.0.2.2"))]
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/old/InputServices": {"InputServices": []},
                 m.SOURCES + "/old/Status": {}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.checkpoint = Mock()
        self.migrator.stream_creation_mode = "SourceIP_IP_UDP"
        entry = {"input": source, "state": "planned"}
        self.migrator.plan_input(entry, {}, joins, [source, destination], "Data1")
        self.assertEqual(entry["state"], "planned", entry.get("error"))
        self.assertIsNone(entry["snapshot"]["reusable_input"])
        self.assertEqual(entry["snapshot"]["join_update"]["after"]["sourceIps"], ["192.0.2.2", "192.0.2.1"])
        self.migrator.stream_creation_mode = "IP_UDP"
        entry = {"input": source, "state": "planned"}
        with self.assertLogs(level="ERROR"):
            self.migrator.plan_input(entry, {}, joins, [source, destination], "Data1")
        self.assertEqual(entry["state"], "blocked")

    def test_shared_join_update_and_rollback_preserve_other_senders(self):
        join = {"id": "join", "interface": "Data1", "targetIp": "239.1.2.3", "vlanId": 0,
                "filter": "Include", "sourceIps": ["192.0.2.2"], "enable": True}
        before = {"filter": "Include", "sourceIps": ["192.0.2.2"], "enable": True}
        after = {"filter": "Include", "sourceIps": ["192.0.2.2", "192.0.2.1"], "enable": True}
        update = {"id": "join", "before": before, "after": after, "sender": "192.0.2.1"}
        sources = [{"id": "new", "xgressSettings": {"interface": "Data1", "targetIp": "239.1.2.3",
                                                      "vlanId": 0, "sourceIp": "192.0.2.1"}}]
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(
            join if path == m.IGMP + "/join" else {"Sources": sources}))
        self.migrator.write = Mock(side_effect=lambda method, path, body: join.update(copy.deepcopy(body)))
        self.migrator.checkpoint = Mock()
        entry = {"input": {"id": "old"}, "destination": "Data1", "new_source_id": "new"}
        self.migrator.extend_join(entry, update)
        self.assertEqual(join["sourceIps"], after["sourceIps"])
        sources.append({"id": "other", "xgressSettings": copy.deepcopy(sources[0]["xgressSettings"])})
        with self.assertRaisesRegex(m.MigrationError, "used by other inputs"):
            self.migrator.restore_extended_join(entry)
        self.assertEqual(join["sourceIps"], after["sourceIps"])
        sources.pop()
        self.migrator.restore_extended_join(entry)
        self.assertEqual(join["sourceIps"], before["sourceIps"])
        join["sourceIps"] = ["192.0.2.2", "192.0.2.1", "192.0.2.3"]
        with self.assertRaisesRegex(m.MigrationError, "refusing to overwrite"):
            self.migrator.restore_extended_join(entry)

    def test_failed_creation_restores_extended_join_or_stops_if_restore_is_unsafe(self):
        entry = {"input": {"id": "old"}, "state": "started", "modified_join": {"id": "join"}}
        self.migrator.restore_extended_join = Mock()
        self.migrator.rollback_input(entry)
        self.migrator.restore_extended_join.assert_called_once_with(entry)
        self.assertEqual(entry["state"], "failed")
        entry["state"] = "started"
        self.migrator.restore_extended_join.side_effect = m.MigrationError("sender used by other input")
        with self.assertLogs(level="ERROR"):
            self.migrator.rollback_input(entry)
        self.assertEqual(entry["state"], "rollback_failed")
        self.assertIn("sender used by other input", entry["rollback_error"])

    def test_input_service_names_are_written_unescaped(self):
        path = m.INPUT_SERVICES + "/new"
        stored = {"xgressSettings": {"serviceId": 112, "serviceUserName": "Service 1"}}
        def write(method, target, body):
            stored["xgressSettings"]["serviceUserName"] = html.escape(body["xgressSettings"]["serviceUserName"])
        self.migrator.write = Mock(side_effect=write)
        self.migrator.get = Mock(side_effect=lambda target: copy.deepcopy(
            stored if target == path else {"InputServices": [{"id": "new"}]}))
        self.migrator.service_settings = Mock(side_effect=lambda service: copy.deepcopy(service["xgressSettings"]))
        self.migrator.source_config = Mock(side_effect=m.MigrationError("services verified"))
        snap = {"source": {}, "services": [{"id": "old", "xgressSettings": {"serviceId": 112,
                                                              "serviceUserName": "CRIME&amp;INV SD"}}]}
        with self.assertRaisesRegex(m.MigrationError, "services verified"):
            self.migrator.verify_new_input(snap, "source", {"old": "new"}, {})
        self.assertEqual(self.migrator.write.call_args.args[2]["xgressSettings"]["serviceUserName"],
                         "CRIME&INV SD")
        self.assertEqual(stored["xgressSettings"]["serviceUserName"], "CRIME&amp;INV SD")

    def test_reused_input_maps_existing_and_creates_only_missing_services(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "sourceIp": "192.0.2.1"}}
        target = copy.deepcopy(source)
        target["id"] = "dest"
        target["xgressSettings"]["interface"] = "Data1"
        s112 = {"id": "old112", "xgressSettings": {"serviceId": 112, "serviceUserName": "source"}}
        s108 = {"id": "old108", "xgressSettings": {"serviceId": 108, "serviceUserName": "new"}}
        d112 = {"id": "dest112", "source": {"id": "dest"},
                "xgressSettings": {"serviceId": 112, "serviceUserName": "existing"}}
        d108 = {"id": "dest108", "source": {"id": "dest"},
                "xgressSettings": {"serviceId": 108, "serviceUserName": "new"}}
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": target,
                 m.INPUT_SERVICES + "/dest112": d112, m.INPUT_SERVICES + "/dest108": d108}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        self.migrator.service_settings = Mock(side_effect=lambda service: copy.deepcopy(service["xgressSettings"]))
        self.migrator.service_by_sid = Mock(side_effect=["dest112", None])
        self.migrator.create = Mock(return_value={"id": "dest108"})
        self.migrator.wait_input_present = Mock()
        self.migrator.apply_consumer = Mock()
        self.migrator.restore_outputs = Mock()
        self.migrator.remaining_references = Mock(return_value=[])
        self.migrator.delete_original_input = Mock()
        self.migrator.checkpoint = Mock()
        entry = {"destination": "Data1", "service_id_map": {}, "created_joins": [], "applied": [],
                 "snapshot": {"source": source, "services": [s112, s108], "joins": [],
                              "reused_joins": ["join"], "consumers": [{"key": ["output_service", "route"]}],
                              "outputs": {}, "reusable_input": {"source": target}}}
        self.migrator.migrate_input(entry, "Data1")
        self.assertEqual(entry["mapping"], {"old": "dest", "old112": "dest112", "old108": "dest108"})
        self.assertEqual(entry["created_services"], ["dest108"])
        self.assertEqual(self.migrator.create.call_args.args[0], m.INPUT_SERVICES)
        self.migrator.create.assert_called_once()
        self.migrator.write.assert_not_called()
        self.assertIn("existing", entry["warning"])
        self.migrator.apply_consumer.assert_called_once()

    def test_ts_backup_is_copied_to_reused_destination_before_outputs_move_and_undone_on_rollback(self):
        backup = {"tsBackupMode": "Revertive", "delayMainToBackup": 2, "delayBackupToMain": 10,
                  "backupActivationMode": "Always", "activeBackupTS": 1, "backupTSs": [{"id": "b1", "url": "u"}]}
        none = {"tsBackupMode": "NonRevertive", "delayMainToBackup": 0, "delayBackupToMain": 10,
                "backupActivationMode": "Always", "activeBackupTS": 0, "backupTSs": []}
        source = {"id": "old", "inputType": "XGRESS", "state": "planned", "xgressSettings": {
            "interface": "Data5", "targetIp": "239.1.2.3", "targetUdp": 5000, "vlanId": 0,
            "sourceIp": "192.0.2.1", "tsBackup": backup}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"].update(interface="Data1", tsBackup=copy.deepcopy(none))
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/dest/InputServices": {"InputServices": []}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        with self.assertRaisesRegex(m.MigrationError, "destination has backup TSs"):
            self.migrator.reusable_input(destination, [], source, {})
        reuse = self.migrator.reusable_input(source, [], destination, {})
        self.assertEqual(reuse["ts_backup"], {"tsBackupMode": "Revertive", "delayMainToBackup": 2,
                                              "delayBackupToMain": 10, "backupActivationMode": "Always",
                                              "backupTSs": [{"id": "b1"}]})
        order = []
        def write(method, path, body):
            order.append(method)
            destination["xgressSettings"]["tsBackup"].update(copy.deepcopy(body["xgressSettings"]["tsBackup"]))
        self.migrator.write = Mock(side_effect=write)
        self.migrator.wait_input_present = Mock()
        self.migrator.apply_consumer = Mock(side_effect=lambda *args: order.append("repoint"))
        self.migrator.restore_outputs = Mock(side_effect=[m.MigrationError("output changed"), None])
        self.migrator.checkpoint = Mock()
        entry = {"input": source, "state": "planned", "destination": "Data1",
                 "snapshot": {"source": source, "services": [], "joins": [], "reused_joins": ["join"],
                              "consumers": [{"key": ["output_service", "route"]}], "outputs": {},
                              "reusable_input": {"source": copy.deepcopy(destination), **reuse}}}
        with self.assertLogs(level="ERROR"):
            self.migrator.execute_input(entry, "Data1")
        self.assertEqual(order, ["PATCH", "repoint", "repoint", "PATCH"])
        self.assertEqual(entry["state"], "rolled_back")
        self.assertEqual(m.ts_backup_config(destination["xgressSettings"]), m.ts_backup_config({"tsBackup": none}))

    def test_reused_input_copies_tags_only_when_destination_has_none_and_undoes_on_rollback(self):
        source = {"id": "old", "inputType": "XGRESS", "xgressSettings": {
            "interface": "Data5", "targetIp": "239.1.2.3", "targetUdp": 5000,
            "vlanId": 0, "sourceIp": "192.0.2.1", "tags": ["source-tag"]}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"].update(interface="Data1", tags=["existing-tag"])
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/dest/InputServices": {"InputServices": []}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.assertIsNone(self.migrator.reusable_input(source, [], destination, {})["tags"])
        destination["xgressSettings"]["tags"] = []
        reuse = self.migrator.reusable_input(source, [], destination, {})
        self.assertEqual(reuse["tags"], ["source-tag"])
        changes = []
        def write(method, path, body):
            tags = copy.deepcopy(body["xgressSettings"]["tags"])
            changes.append(tags)
            destination["xgressSettings"]["tags"] = tags
        self.migrator.write = Mock(side_effect=write)
        self.migrator.wait_input_present = Mock()
        self.migrator.restore_outputs = Mock(side_effect=[m.MigrationError("output changed"), None])
        self.migrator.checkpoint = Mock()
        entry = {"input": source, "state": "planned", "destination": "Data1",
                 "snapshot": {"source": source, "services": [], "joins": [], "reused_joins": ["join"],
                              "consumers": [], "outputs": {}, "reusable_input": reuse}}
        with self.assertLogs(level="ERROR"):
            self.migrator.execute_input(entry, "Data1")
        self.assertEqual(changes, [["source-tag"], []])
        self.assertEqual(entry["state"], "rolled_back")

    def test_merge_is_blocked_when_outputs_follow_a_differently_named_input_service(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 10, "sourceIp": "192.0.2.1"}}
        destination = copy.deepcopy(source)
        destination["id"] = "dest"
        destination["xgressSettings"]["interface"] = "Data1"
        original = {"id": "old104", "source": {"id": "old"},
                    "xgressSettings": {"serviceId": 104, "serviceUserName": "CBC VANCOUVER SD"}}
        existing = {"id": "dest104", "source": {"id": "dest"},
                    "xgressSettings": {"serviceId": 104, "serviceUserName": "CTV Vancouver"}}
        join = {"id": "new-join", "interface": "Data1", "targetIp": "239.1.2.3", "vlanId": 10,
                "filter": "Include", "sourceIps": ["192.0.2.1"], "enable": True}
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/dest": destination,
                 m.SOURCES + "/old/InputServices": {"InputServices": [original]},
                 m.SOURCES + "/old/Status": {}, m.INPUT_SERVICES + "/old104": original,
                 m.INPUT_SERVICES + "/dest104": existing,
                 m.SOURCES + "/dest/InputServices": {"InputServices": [existing]}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": value["inputType"], "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.service_settings = Mock(side_effect=lambda service: copy.deepcopy(service["xgressSettings"]))
        self.migrator.consumers_of = Mock(return_value=([("output_service", "o1")], []))
        self.migrator.snapshot = Mock(return_value={})
        self.migrator.signature = Mock()
        self.migrator.checkpoint = Mock()
        for force_name, state in ((False, "blocked"), (True, "planned")):
            with self.subTest(forceName=force_name):
                self.migrator.snapshot_consumer = Mock(return_value={
                    "key": ["output_service", "o1"], "routing": {"inputService": {"id": "old104"}},
                    "outputs": ["ts"], "force": {"forceName": force_name, "forceSID": False}})
                entry = {"input": source, "state": "planned"}
                with self.assertLogs(level="ERROR") if state == "blocked" else contextlib.nullcontext():
                    self.migrator.plan_input(entry, {}, [join], [source, destination], "Data1")
                self.assertEqual(entry["state"], state, entry.get("error"))
                if state == "blocked":
                    self.assertIn("'CBC VANCOUVER SD' would become 'CTV Vancouver'", entry["error"])

    def test_input_without_join_gets_the_join_managed_mode_would_create(self):
        # Inputs created in Manual mode keep no join after Managed is restored (verified on V26).
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3",
                                     "targetUdp": 5000, "vlanId": 0, "sourceIp": "192.0.2.1"}}
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/old/InputServices": {"InputServices": []},
                 m.SOURCES + "/old/Status": {}}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.checkpoint = Mock()
        join = {"interface": "Data1", "targetIp": "239.1.2.3", "vlanId": 0, "filter": "Include",
                "sourceIps": ["192.0.2.1"], "enable": True}
        for managed, expected in ((True, join), (False, None)):
            with self.subTest(managed=managed):
                self.migrator.managed_joins = managed
                entry = {"input": source, "state": "planned"}
                self.migrator.plan_input(entry, {}, [], [source], "Data1")
                self.assertEqual(entry["snapshot"]["managed_join"], expected)
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": "XGRESS", "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.create = Mock(side_effect=lambda collection, *args: {"id": collection + "-new"})
        self.migrator.wait_input_present = Mock()
        self.migrator.verify_new_input = Mock()
        self.migrator.restore_outputs = Mock()
        entry = {"destination": "Data1", "service_id_map": {}, "created_joins": [], "applied": [],
                 "snapshot": {"source": source, "services": [], "joins": [], "reused_joins": [],
                              "consumers": [], "outputs": {}, "managed_join": join}}
        self.migrator.migrate_input(entry, "Data1")
        self.assertEqual([c.args[:3] for c in self.migrator.create.call_args_list][1], (m.IGMP, "igmp", join))
        self.assertEqual(entry["created_joins"], [m.IGMP + "-new"])

    def test_offline_used_discovered_services_are_posted_and_unused_ones_left_to_vdcm(self):
        # V26 renames a POSTed "Program <sid>" service and deletes it when the name is set back.
        triggers = {"triggerMode": "Default", "triggers": [{"trigger": "LinkLoss"}]}
        named = {"id": "o109", "xgressSettings": {"serviceId": 109, "serviceUserName": "AMI EN SD",
                                                  "serviceLossTriggers": triggers}}
        auto = {"id": "o105", "xgressSettings": {"serviceId": 105, "serviceUserName": "Program 105",
                                                 "serviceLossTriggers": triggers}}
        self.assertEqual([m.discovered_service(s) for s in (named, auto)], [False, True])
        source = {"id": "old", "inputType": "XGRESS", "xgressSettings": {"interface": "Data5", "sourceIp": "192.0.2.1"}}
        listed = []
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(
            {m.SOURCES + "/old": source}.get(path) or {"InputServices": listed}))
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        self.migrator.source_config = Mock(side_effect=lambda value: {
            "inputType": "XGRESS", "xgressSettings": copy.deepcopy(value["xgressSettings"])})
        self.migrator.create = Mock(side_effect=lambda collection, *args: {"id": collection + "-new"})
        self.migrator.wait_input_present = Mock()
        self.migrator.verify_new_input = Mock()
        self.migrator.restore_outputs = Mock()
        self.migrator.apply_consumer = Mock()
        self.migrator.skip_stream_check = True
        for used, found in ((False, False), (True, True), (True, False)):
            with self.subTest(used=used, found=found):
                listed[:] = [{"id": "new105", "xgressSettings": {"serviceId": 105}}] if found else []
                self.migrator.create.reset_mock()
                entry = {"destination": "Data1", "service_id_map": {}, "created_joins": [], "applied": [],
                         "snapshot": {"source": source, "services": [named, auto], "joins": [], "reused_joins": [],
                                      "consumers": [{"key": ["output_service", "s"],
                                                     "routing": {"inputService": {"id": "o105" if used else "o109"}}}],
                                      "outputs": {}}}
                self.migrator.migrate_input(entry, "Data1")
                self.assertEqual(entry["mapping"].get("o105"),
                                 "new105" if found else m.INPUT_SERVICES + "-new" if used else None)
                self.assertEqual("o105" in entry.get("not_recreated_services", []), not used and not found)
                self.assertEqual([c.args[0] for c in self.migrator.create.call_args_list],
                                 [m.SOURCES, m.INPUT_SERVICES] + ([m.INPUT_SERVICES] if used and not found else []))
                if used and not found:
                    payload = self.migrator.create.call_args_list[-1].args[2]
                    self.assertEqual(payload["xgressSettings"]["serviceLossTriggers"], triggers)
                    self.assertEqual(entry["placeholder_services"]["o105"], m.INPUT_SERVICES + "-new")

    def test_planning_allows_used_stream_discovered_service_without_stream_check(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3", "targetUdp": 5000,
                                     "vlanId": 0, "sourceIp": "192.0.2.1"}}
        auto = {"id": "o105", "source": {"id": "old"}, "xgressSettings": {
            "serviceId": 105, "serviceUserName": "Program 105", "serviceLossTriggers": {"triggerMode": "Default"}}}
        paths = {m.SOURCES + "/old": source, m.SOURCES + "/old/InputServices": {"InputServices": [auto]},
                 m.SOURCES + "/old/Status": {}, m.INPUT_SERVICES + "/o105": auto}
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(paths[path]))
        self.migrator.consumers_of = Mock(return_value=([("output_service", "s")], []))
        self.migrator.snapshot_consumer = Mock(return_value={
            "key": ["output_service", "s"], "routing": {"inputService": {"id": "o105"}}, "outputs": []})
        self.migrator.checkpoint = Mock()
        for skip in (True, False):
            with self.subTest(skip_stream_check=skip):
                self.migrator.skip_stream_check = skip
                entry = {"input": source, "state": "planned"}
                self.migrator.plan_input(entry, {}, [], [source], "Data1")
                self.assertEqual(entry["state"], "planned", entry.get("error"))

    def test_placeholder_name_is_accepted_only_for_created_discovered_service(self):
        original = {"id": "old105", "xgressSettings": {"serviceId": 105, "serviceUserName": "Program 105",
                    "serviceLossTriggers": {"triggerMode": "Default"}}}
        current = copy.deepcopy(original)
        current["xgressSettings"]["serviceUserName"] = "Service 105"
        self.migrator.service_settings = Mock(side_effect=lambda s: copy.deepcopy(s["xgressSettings"]))
        entry = {"placeholder_services": {"old105": "new105"}}
        expected = self.migrator.expected_service_settings(original, "new105", current, entry)
        self.assertEqual(expected, current["xgressSettings"])
        self.assertIn("Default triggers retained", entry["warning"])
        self.assertEqual(self.migrator.expected_service_settings(original, "other", current, entry),
                         original["xgressSettings"])
        current["xgressSettings"]["serviceUserName"] = "unexpected"
        self.assertEqual(self.migrator.expected_service_settings(original, "new105", current, entry),
                         original["xgressSettings"])

    def test_only_approved_output_placeholder_names_are_accepted(self):
        expected = {"services": [{"output": {"name": "Program 105", "forceName": False}},
                                 {"output": {"name": "Other", "forceName": False}}]}
        current = {"services": [{"output": {"name": "Service 105", "forceName": False}},
                                {"output": {"name": "Unexpected", "forceName": False}}]}
        self.migrator.accept_placeholder_names(expected, current, ["a", "b"], {"a": "Service 105"})
        self.assertEqual(expected["services"][0]["output"]["name"], "Service 105")
        self.assertEqual(expected["services"][1]["output"]["name"], "Other")

    def test_rolled_back_services_are_forgotten_even_if_vdcm_deleted_them(self):
        self.migrator.restore_outputs = Mock()
        self.migrator.delete_resource = Mock()
        self.migrator.delete_source = Mock()
        self.migrator.checkpoint = Mock()
        self.migrator.get = Mock(return_value={"InputServices": []})
        self.migrator._known_ids[m.INPUT_SERVICES] = {"gone", "kept"}
        entry = {"input": {"id": "old"}, "state": "source_created", "new_source_id": "new",
                 "service_id_map": {"old1": "gone"}, "applied": [], "created_joins": [],
                 "snapshot": {"consumers": [], "outputs": {}}}
        self.migrator.rollback_input(entry)
        self.assertEqual(entry["state"], "rolled_back")
        self.assertEqual(self.migrator._known_ids[m.INPUT_SERVICES], {"kept"})

    def test_original_services_are_deleted_before_its_join(self):
        deleted = []
        def delete(path):
            if path.endswith("/s2"):
                raise m.APIError("DELETE", path, 409, "Delete not possible")
            deleted.append(path)
        self.migrator.delete_resource = Mock(side_effect=delete)
        self.migrator.delete_source = Mock()
        self.migrator.checkpoint = Mock()
        entry = {"snapshot": {"source": {"id": "src", "xgressSettings": {
            "interface": "Data5", "targetIp": "239.1.1.1", "vlanId": 0}},
            "services": [{"id": "s1"}, {"id": "s2"}], "joins": [{"id": "join"}]}}
        with self.assertRaises(m.APIError):
            self.migrator.delete_original_input(entry, "Data1", [])
        self.assertEqual(deleted, [m.INPUT_SERVICES + "/s1"])
        self.migrator.delete_source.assert_not_called()

    def test_rollback_of_reused_input_never_deletes_existing_destination(self):
        self.migrator.restore_outputs = Mock()
        self.migrator.delete_source = Mock()
        self.migrator.delete_resource = Mock()
        self.migrator.checkpoint = Mock()
        entry = {"input": {"id": "old"}, "state": "source_created", "new_source_id": "dest",
                 "reused_destination": True, "created_services": ["new-service"], "applied": [],
                 "snapshot": {"consumers": [], "outputs": {}}}
        with self.assertLogs(level="ERROR"):
            self.migrator.rollback_input(entry)
        self.assertEqual(entry["state"], "rollback_failed")
        self.assertIn("new-service", entry["rollback_error"])
        self.migrator.delete_source.assert_not_called()
        self.migrator.delete_resource.assert_not_called()

    def test_reused_input_not_receiving_does_not_create_services(self):
        source = {"id": "old", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "sourceIp": "192.0.2.1"}}
        target = copy.deepcopy(source)
        target["id"] = "dest"
        target["xgressSettings"]["interface"] = "Data1"
        self.migrator.get = Mock(side_effect=lambda path: copy.deepcopy(
            {m.SOURCES + "/old": source, m.SOURCES + "/dest": target}[path]))
        self.migrator.wait_input_present = Mock(side_effect=m.MigrationError("no stream"))
        self.migrator.create = Mock()
        self.migrator.checkpoint = Mock()
        entry = {"snapshot": {"source": source, "services": [{"id": "service"}],
                              "reusable_input": {"source": target}}}
        with self.assertRaisesRegex(m.MigrationError, "no stream"):
            self.migrator.migrate_input(entry, "Data1")
        self.migrator.create.assert_not_called()

    def test_mode_switch_blocks_inputs_whose_source_or_join_changed(self):
        backup = {"id": "b", "xgressSettings": {"interface": "Data1", "sourceIps": ["192.0.2.9"]}}
        source = {"id": "source", "inputType": "XGRESS",
                  "xgressSettings": {"interface": "Data5", "targetIp": "239.1.2.3", "vlanId": 0,
                                     "targetUdp": 5000, "sourceIps": ["192.0.2.1"],
                                     "tsBackup": {"backupTSs": [backup]}}}
        join = {"id": "join", "interface": "Data5", "targetIp": "239.1.2.3", "vlanId": 0,
                "filter": "Include", "sourceIps": ["192.0.2.1"], "enable": True}
        other = {**join, "id": "other", "targetIp": "239.9.9.9"}
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        for change in ("none", "udp", "join", "source_ips", "gone"):
            with self.subTest(change=change):
                manual_source = copy.deepcopy(source)
                manual_joins = [copy.deepcopy(join), {**other, "enable": False}]
                if change == "source_ips":
                    manual_source["xgressSettings"]["sourceIps"] = ["192.0.2.2"]
                else:
                    manual_source["xgressSettings"].pop("sourceIps")
                    manual_source["xgressSettings"]["tsBackup"]["backupTSs"][0]["xgressSettings"].pop("sourceIps")
                if change == "udp":
                    manual_source["xgressSettings"]["targetUdp"] = 5001
                if change == "join":
                    manual_joins[0]["sourceIps"] = ["192.0.2.2"]
                entry = {"input": source, "state": "planned"}
                sources = [] if change == "gone" else [manual_source]
                if change == "none":
                    self.migrator.check_igmp_switch(entry, [join, other], sources, manual_joins)
                    self.assertEqual(entry["state"], "planned")
                else:
                    with self.assertLogs(level="ERROR"):
                        self.migrator.check_igmp_switch(entry, [join, other], sources, manual_joins)
                    self.assertEqual(entry["state"], "blocked")
                    self.assertIn("changed after mode switch", entry["error"])

    def test_alternates_wait_for_vdcm_to_settle_on_the_same_on_air_source(self):
        original = {"alternateSources": [{"sourceServiceId": "old", "activeState": "Inactive",
                                          "backupServices": [{"backupServiceId": "b", "activeState": "Active"}]}]}
        settled = m.remap(original, {"old": "new"})
        flipped = copy.deepcopy(settled)
        flipped["alternateSources"][0]["activeState"] = "Active"
        flipped["alternateSources"][0]["backupServices"][0]["activeState"] = "Inactive"
        self.migrator.schemas.project.side_effect = lambda value, schema, location=None: m.without_key(value, "activeState")
        self.migrator.alternates_target = Mock(side_effect=lambda path, value, mapping: m.without_key(
            m.remap(value, mapping), "activeState"))
        for states, timeout, fails in (([flipped, settled], 5, False), ([flipped, flipped], 0, True)):
            with self.subTest(fails=fails), patch.object(m.time, "sleep"):
                self.migrator.verify_timeout = timeout
                self.migrator.get = Mock(side_effect=copy.deepcopy(states))
                if fails:
                    with self.assertRaisesRegex(m.MigrationError, "selection changed"):
                        self.migrator.apply_alternates("/alt", original, {"old": "new"})
                else:
                    self.migrator.apply_alternates("/alt", original, {"old": "new"})
                self.migrator.write.assert_not_called()

    def test_output_routing_put_keeps_service_force_flags(self):
        # vDCM sets forceName whenever the routing PUT sends 'name'; the routing view has no flags.
        states = iter([{"inputService": {"id": "old"}}])
        self.migrator.get = Mock(side_effect=lambda path: next(states, {"inputService": {"id": "new"}}))
        self.migrator.apply_alternates = Mock()
        self.migrator.schemas.payload.side_effect = lambda path, method, value: copy.deepcopy(value)
        routing = {"inputService": {"id": "old"},
                   "outputService": {"name": "CMT SD", "sid": 102, "outputTS": {"id": "ts", "name": "TS"}}}
        consumer = {"key": ("output_service", "s1"), "routing": routing, "alternates": {},
                    "force": {"forceName": False, "forceSID": False}}
        self.migrator.apply_consumer(consumer, {"old": "new"}, {})
        (method, path, body), = [c.args for c in self.migrator.write.call_args_list]
        self.assertEqual((method, body["inputService"]), ("PUT", {"id": "new"}))
        self.assertEqual(body["outputService"], {"name": "CMT SD", "sid": 102, "outputTS": {"id": "ts"},
                                                 "forceName": False, "forceSID": False})

    def test_abr_flow_input_is_patched_never_put(self):
        # vDCM V26 answers any v3 ABR PUT with HTTP 500 and deletes the flow.
        states = iter([{"inputService": {"id": "old"}}])
        self.migrator.get = Mock(side_effect=lambda path: next(states, {"inputService": {"id": "new"}}))
        self.migrator.flow_config = Mock(return_value={})
        self.migrator.apply_alternates = Mock()
        consumer = {"key": ("flow", m.ABR, "f1"), "alternates": {},
                    "flow": {"inputService": {"id": "old"}, "outputs": []}}
        self.migrator.apply_consumer(consumer, {"old": "new"}, {})
        (method, path, body), = [c.args for c in self.migrator.write.call_args_list]
        self.assertEqual((method, body), ("PATCH", {"inputService": {"id": "new"}}))
        self.assertIn("keepInputs=true", path)

    def test_backups_are_detached_before_source_delete(self):
        # DELETE of a source cascades to its backup sources, which may be live inputs.
        source = {"inputType": "XGRESS", "xgressSettings": {"tsBackup": {"activeBackupTS": 1,
                                                                         "backupTSs": [{"id": "b"}]}}}
        detached = {"inputType": "XGRESS", "xgressSettings": {"tsBackup": {"backupTSs": []}}}
        self.migrator.get = Mock(side_effect=[source, detached])
        order = []
        self.migrator.write.side_effect = lambda *a: order.append(a[0])
        self.migrator.delete_resource = Mock(side_effect=lambda p: order.append("DELETE"))
        self.migrator.delete_source("s1")
        self.assertEqual(order, ["PATCH", "DELETE"])
        self.assertEqual(self.migrator.write.call_args.args[2]["xgressSettings"]["tsBackup"],
                         {"activeBackupTS": 0, "backupTSs": []})

    def test_remapped_merged_alternate_is_not_an_activation_change(self):
        def alternates(merged):
            return {"alternateSources": [{"activeState": "Active", "backupServices": [],
                                          "mergedServices": [{"mergedServiceId": merged, "backupServices": []}]}]}
        self.migrator.schemas.payload = lambda path, method, value: value
        self.migrator.schemas.project = lambda value, schema, location=None: value
        self.migrator.wait = Mock()
        self.migrator.get = Mock(return_value=alternates("new"))
        self.migrator.apply_alternates("/alt", alternates("old"), {"old": "new"})
        self.migrator.write.assert_not_called()

    def test_new_input_on_backup_ts_is_not_ready(self):
        statuses = iter([{"inputPresent": True, "xgressStatus": {"tsInBackup": True}},
                         {"inputPresent": True, "xgressStatus": {"tsInBackup": False}}])
        self.migrator.get = Mock(side_effect=lambda path: next(statuses))
        with patch("time.sleep"):
            self.migrator.wait_input_present("new")
        self.assertEqual(self.migrator.get.call_count, 2)

    def test_floating_backup_waits_for_own_multicast_sender(self):
        # In Floating mode tsInBackup stays false while the backup TS is used.
        present = {"inputPresent": True, "xgressStatus": {"tsInBackup": False}}
        responses = iter([present, {"xgressSettings": {"sourceIp": "0.0.0.0"}},
                          present, {"xgressSettings": {"sourceIp": "192.0.2.1"}}])
        self.migrator.get = Mock(side_effect=lambda path: next(responses))
        with patch("time.sleep"):
            self.migrator.wait_input_present("new", require_main_stream=True)
        self.assertEqual(self.migrator.get.call_count, 4)

    def test_skip_stream_check_does_not_wait_for_stream(self):
        self.migrator.skip_stream_check = True
        self.migrator.get = Mock(return_value={"inputPresent": False})
        with self.assertLogs(level="WARNING"):
            self.migrator.wait_input_present("new", require_main_stream=True)
        self.migrator.get.assert_not_called()

    def test_rescan_reads_only_consumer_collections_and_rejects_unreadable(self):
        def scan(endpoints, workers):
            self.migrator.unscanned.append([m.INPUT_SERVICES, "read timeout"])
            return {}
        self.migrator.unscanned = [["/api/v2/ABRServices", "403"]]
        self.migrator.reference_scan = Mock(side_effect=scan)
        with self.assertRaisesRegex(m.MigrationError, "read timeout"):
            self.migrator.rescan(4)
        self.assertEqual(self.migrator.reference_scan.call_args.args, (list(m.RESCAN_ENDPOINTS), 4))
        self.assertEqual(self.migrator.unscanned, [["/api/v2/ABRServices", "403"]])

    def test_replan_rereads_only_sources_and_joins(self):
        scan = {m.SOURCES: {"Sources": []}, m.IGMP: {"igmp": []}, m.ROUTES: {"routes": ["kept"]}}
        fresh = {m.SOURCES: {"Sources": [{"id": "new"}]}, m.IGMP: {"igmp": [{"id": "join"}]}}
        self.migrator.get = Mock(side_effect=lambda path: fresh[path])
        self.migrator.rescan = Mock()
        self.migrator.plan_input = Mock()
        self.migrator.replan_input({"input": {"id": "in"}}, scan, "Data1")
        self.migrator.rescan.assert_not_called()
        used, joins, sources = self.migrator.plan_input.call_args.args[1:4]
        self.assertEqual(used, {**scan, **fresh})
        self.assertEqual((joins, sources), ([{"id": "join"}], [{"id": "new"}]))
        # Sharing only an output TS (e.g. an MPTS) cannot change the sources or joins planning uses.
        snap = lambda ip: {"source": {"xgressSettings": {"targetIp": ip}}, "consumers": [], "outputs": {"mpts": {}}}
        self.migrator.get.reset_mock()
        self.migrator.replan_input({"input": {"id": "in"}, "snapshot": snap("239.0.0.1")}, scan, "Data1",
                                   [{"input": {"id": "other"}, "snapshot": snap("239.0.0.2")}])
        self.migrator.get.assert_not_called()
        self.assertEqual(self.migrator.plan_input.call_args.args[1], scan)

    def test_outputs_are_verified_per_routed_service_except_where_flows_feed_them(self):
        consumers = [{"key": ["output_service", "a"], "outputs": ["mpts"]},
                     {"key": ["output_service", "b"], "outputs": ["mpts"]},
                     {"key": ["output_service", "c"], "outputs": ["flow-ts"]},
                     {"key": ["flow", m.LTS, "f"], "outputs": ["flow-ts"]},
                     {"key": ["ts_backup", "x", "xgressSettings"], "outputs": []}]
        self.assertEqual(self.migrator.output_scope(consumers), {"mpts": {"a", "b"}, "flow-ts": None})
        self.migrator.snapshot = Mock(return_value={"services": []})
        self.migrator.normalized_signature = Mock(return_value={})
        self.migrator.restore_outputs({"mpts": {"services": [], "scope": ["a", "b"]}}, {})
        self.migrator.snapshot.assert_called_once_with("mpts", ["a", "b"])

    def test_replan_only_when_earlier_input_touched_consumers_outputs_or_group(self):
        def entry(id, ip, keys=(), outputs=()):
            return {"input": {"id": id}, "snapshot": {
                "source": {"xgressSettings": {"targetIp": ip, "vlanId": 0}},
                "consumers": [{"key": list(k)} for k in keys], "outputs": dict.fromkeys(outputs)}}
        first = entry("a", "239.0.0.1", [("output_service", "s1")], ["ts1"])
        cases = {"independent": (entry("b", "239.0.0.2", [("output_service", "s2")], ["ts2"]), False),
                 "shared consumer": (entry("b", "239.0.0.2", [("output_service", "s1")]), True),
                 "shared output": (entry("b", "239.0.0.2", outputs=["ts1"]), True),
                 "same group": (entry("b", "239.0.0.1"), True),
                 "ts backup of earlier": (entry("b", "239.0.0.2", [("ts_backup", "a", "xgressSettings")]), True)}
        for name, (later, expected) in cases.items():
            with self.subTest(name):
                self.assertIs(self.migrator.needs_replan(later, [first]), expected)
        # The earlier input was this input's TS backup, so it repointed this input's backup list.
        backup = entry("a", "239.0.0.9", [("ts_backup", "b", "xgressSettings")])
        self.assertIs(self.migrator.needs_replan(entry("b", "239.0.0.2"), [backup]), True)

    def test_originals_deleted_after_one_scan_and_kept_when_still_referenced(self):
        def entry(id):
            return {"input": {"id": id}, "state": "consumers_repointed", "new_source_id": "new-" + id,
                    "snapshot": {"source": {"id": id}, "services": []}}
        done, referenced, failed = entry("done"), entry("referenced"), entry("failed")
        self.migrator.entries = [done, referenced, failed, {"input": {"id": "x"}, "state": "blocked"}]
        self.migrator.rescan = Mock(return_value={m.SOURCES: {"Sources": [{"id": "done"}]}})
        self.migrator.consumers_of = Mock(side_effect=lambda scan, source, services: (
            [("output_service", "s")] if source["id"] == "referenced" else [], []))
        deleted = []
        def delete(entry, destination, sources):
            if entry is failed:
                raise m.MigrationError("409")
            deleted.append((entry["input"]["id"], [s["id"] for s in sources]))
        self.migrator.delete_original_input = Mock(side_effect=delete)
        self.migrator.checkpoint = Mock()
        with self.assertLogs(level="INFO"):
            self.migrator.finish_inputs("Data1")
        self.migrator.rescan.assert_called_once()
        self.assertEqual(deleted, [("done", ["done"])])
        self.assertEqual([e["state"] for e in (done, referenced, failed)],
                         ["migrated", "original_kept", "failed_manual_action"])
        self.assertIn("new-referenced", referenced["error"])
        self.assertIn("output_service", referenced["error"])

    def rollback_entry(self, references):
        entry = {"input": {"id": "orig"}, "state": "input_present", "new_source_id": "new",
                 "applied": [("output_service", "a"), ("output_service", "b")], "created_joins": ["j"],
                 "snapshot": {"outputs": {}, "consumers": [{"key": ("output_service", "a")},
                                                           {"key": ("output_service", "b")}]}}
        restored = []

        def apply(consumer, mapping, entry):
            if consumer["key"][1] == "b":
                raise m.MigrationError("HTTP 409 stale")
            restored.append(consumer["key"][1])

        self.migrator.apply_consumer = Mock(side_effect=apply)
        self.migrator.restore_outputs = Mock()
        self.migrator.get = Mock(return_value={"InputServices": [{"id": "new-svc"}]})
        self.migrator.remaining_references = Mock(return_value=references)
        self.migrator.delete_resource = Mock()
        self.migrator.delete_source = Mock()
        self.migrator.rollback_input(entry)
        return entry, restored

    def test_rollback_continues_after_consumer_failure_and_cleans_unused_new_input(self):
        entry, restored = self.rollback_entry([])
        self.assertEqual(restored, ["a"])
        self.assertEqual(entry["state"], "rollback_failed")
        self.assertIn("stale", entry["rollback_error"])
        self.migrator.delete_source.assert_called_once_with("new")

    def test_rollback_keeps_new_input_that_is_still_referenced(self):
        entry, _ = self.rollback_entry(["('output_service', 'b')"])
        self.migrator.delete_source.assert_not_called()
        self.migrator.delete_resource.assert_not_called()
        self.assertIn("still referenced", entry["rollback_error"])


class FixtureClient:
    """Small API fixture exercising the real snapshot, clone, and deletion code."""

    def __init__(self):
        self.calls = []
        self.outputs = {
            "old": {"id": "old", "interface": "Data2", "outputType": "XGRESS",
                    "name": "Original name", "streaming": "On", "tags": ["Folder with spaces"]},
        }
        self.settings = {"old": {suffix: {"setting": 7} for suffix in m.TS_PARTS}}
        properties = {
            "id": {"type": "string", "readOnly": True}, "interface": {"type": "string"},
            "outputType": {"type": "string"}, "name": {"type": "string"},
            "streaming": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
        }
        output_schema = {"type": "object", "properties": properties}
        part_schema = {"type": "object", "properties": {"setting": {"type": "integer"}}}

        def operation(schema):
            return {"parameters": [{"in": "body", "schema": schema}]}

        paths = {m.TS: {"post": operation(output_schema)}}
        for suffix in m.TS_PARTS:
            method = "patch" if suffix.endswith("TablePlayout") else "put"
            paths[m.TS + "/{id}/" + suffix] = {method: operation(part_schema)}
        for suffix in m.COLLECTIONS:
            paths[m.TS + "/{id}/" + suffix] = {"post": operation(part_schema)}
        self.swagger = {"definitions": {"Output": output_schema}, "paths": paths}
        self.config = {"videoPorts": [
            {"portName": "Port 3", "interface": "Data2", "portType": "InputOutput", "active": True},
            {"portName": "Port 5", "interface": "Data3", "portType": "InputOutput", "active": True},
        ]}

    def request(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        path = path.split("?")[0]
        if path == "/api/swagger.json":
            return self.swagger
        if path == "/api/v2/AppSettings/Xgress/Configuration":
            return copy.deepcopy(self.config)
        if path == m.ABR:
            raise m.APIError(method, path, 403, "Forbidden")
        if path == m.LTS:
            return {"LinearTranscodeServices": [], "count": 0}
        if path == m.TS:
            if method == "GET":
                return {"OutputTSs": copy.deepcopy(list(self.outputs.values()))}
            if method == "POST":
                self.outputs["new"] = {"id": "new", **copy.deepcopy(body)}
                self.settings["new"] = {suffix: {"setting": 1} for suffix in m.TS_PARTS}
                return copy.deepcopy(self.outputs["new"])
        relative = path[len(m.TS) + 1:]
        output_id, _, suffix = relative.partition("/")
        if suffix == "OutputServices":
            return {"OutputServices": []}
        if suffix in m.COLLECTIONS:
            return {suffix.split("/")[-1]: []}
        if suffix in m.TS_PARTS:
            if method in ("PUT", "PATCH"):
                self.settings[output_id][suffix] = copy.deepcopy(body)
            return copy.deepcopy(self.settings[output_id][suffix])
        if method == "GET":
            if output_id not in self.outputs:
                raise m.APIError(method, path, 404, "Not Found")
            return copy.deepcopy(self.outputs[output_id])
        if method == "PATCH":
            if "interface" in body:
                raise m.APIError(method, path, 409, json.dumps({
                    "errors": [{"field_name": "interface", "error": "Restricted to change the 'interface' value"}],
                }))
            self.outputs[output_id].update(body)
            return None
        if method == "DELETE":
            del self.outputs[output_id]
            return None
        raise AssertionError((method, path))


class WorkflowTests(unittest.TestCase):
    def tearDown(self):
        self.close_logging()

    @staticmethod
    def close_logging():
        for handler in list(m.logging.getLogger().handlers):
            handler.close()
            m.logging.getLogger().removeHandler(handler)

    def test_named_output_restores_name_and_nondefault_parts_before_source_delete(self):
        client = FixtureClient()
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(client, m.Schemas(client.swagger), Path(directory), verify_timeout=0.01)
            snapshot = migrator.snapshot("old")
            entry = {"output": snapshot["output"], "state": "planned"}
            migrator.entries.append(entry)
            migrator.migrate(snapshot, "Data3", entry)
        self.assertEqual(entry["state"], "migrated")
        self.assertNotIn("old", client.outputs)
        self.assertEqual(client.outputs["new"]["name"], "Original name")
        self.assertEqual(client.outputs["new"]["streaming"], "On")
        self.assertEqual(client.outputs["new"]["interface"], "Data3")
        self.assertEqual(client.outputs["new"]["tags"], ["Folder with spaces"])
        create = next(c for c in client.calls if c[0] == "POST" and c[1].startswith(m.TS))
        self.assertEqual(create[2]["tags"], ["Folder with spaces"])
        self.assertEqual(client.settings["new"], client.settings["old"])
        delete_index = next(i for i, c in enumerate(client.calls) if c[0] == "DELETE")
        rename_index = next(i for i, c in enumerate(client.calls)
                            if c[0] == "PATCH" and c[2] == {"name": "Original name"})
        self.assertGreater(rename_index, delete_index)
        self.assertTrue(all(i < delete_index for i, c in enumerate(client.calls)
                            if c[0] in ("PUT",) or c[1].endswith("/TablePlayout") and c[0] == "PATCH"))

    def test_main_dry_run_never_mutates_and_writes_complete_workbook(self):
        client = FixtureClient()
        with tempfile.TemporaryDirectory() as directory, patch.object(m, "Client", return_value=client):
            code = m.main([
                "--username", "user", "--password", "password",
                "--source", "Port 3", "--destination", "Port 5",
                "--dry-run", "--report-dir", directory,
            ])
            self.assertEqual(code, 0)
            self.assertTrue(all(method == "GET" for method, _, _ in client.calls))
            reports = list(Path(directory).glob("*/migration.xlsx"))
            self.assertEqual(len(reports), 1)
            results = json.loads(reports[0].with_name("results.json").read_text())
            self.assertEqual(results[0]["state"], "planned")
            with zipfile.ZipFile(reports[0]) as archive:
                sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
                ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                values = [[c.find("x:is/x:t", ns).text or "" for c in r.findall("x:c", ns)]
                          for r in sheet.findall("x:sheetData/x:row", ns)]
                folder = values[0].index("Folder")
                self.assertEqual(values[1][folder], "Folder with spaces")
            self.close_logging()

    def test_missing_folder_on_replacement_never_deletes_original(self):
        client = FixtureClient()
        original_request = client.request

        def request(method, path, body=None):
            response = original_request(method, path, body)
            if method == "POST" and path.startswith(m.TS):
                client.outputs["new"]["tags"] = []
            return response

        client.request = request
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(client, m.Schemas(client.swagger), Path(directory), verify_timeout=0.001)
            snapshot = migrator.snapshot("old")
            entry = {"output": snapshot["output"], "state": "planned"}
            migrator.entries.append(entry)
            with self.assertRaisesRegex(m.MigrationError, "/tags"):
                migrator.migrate(snapshot, "Data3", entry)
        self.assertIn("old", client.outputs)
        self.assertFalse(any(c[0] == "DELETE" for c in client.calls))

    def test_frozen_report_directory_is_beside_executable_not_extraction_directory(self):
        with patch.object(m.sys, "frozen", True, create=True), \
                patch.object(m.sys, "executable", "/opt/vdcm-migrate/migrate-outputs"):
            self.assertEqual(m.default_report_dir(), Path("/opt/vdcm-migrate/runs"))

    def test_in_place_migration_retains_id_and_never_deletes(self):
        client = FixtureClient()
        original_request = client.request

        def request(method, path, body=None):
            if method == "PATCH" and body == {"interface": "Data3"}:
                client.calls.append((method, path, body))
                client.outputs["old"]["interface"] = "Data3"
                return None
            return original_request(method, path, body)

        client.request = request
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.Migrator(client, m.Schemas(client.swagger), Path(directory), verify_timeout=0.01)
            snapshot = migrator.snapshot("old")
            entry = {"output": snapshot["output"], "state": "planned"}
            migrator.entries.append(entry)
            migrator.migrate(snapshot, "Data3", entry)
        self.assertEqual(entry["new_id"], "old")
        self.assertEqual(entry["method"], "PATCH")
        self.assertEqual(client.outputs["old"]["tags"], ["Folder with spaces"])
        self.assertFalse(any(c[0] in ("POST", "DELETE") for c in client.calls))

    def test_main_continues_after_one_output_failure(self):
        client = FixtureClient()
        client.outputs["second"] = {**client.outputs["old"], "id": "second", "name": "Second"}
        client.settings["second"] = copy.deepcopy(client.settings["old"])
        visited = []

        def migrate(instance, snapshot, destination, entry):
            visited.append(snapshot["output"]["id"])
            if snapshot["output"]["id"] == "old":
                raise m.MigrationError("Application rejected first output")
            entry.update(state="migrated", new_id="new-second")

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(m, "Client", return_value=client), patch.object(m.Migrator, "migrate", migrate):
                code = m.main([
                    "--username", "user", "--password", "password",
                    "--source", "Port 3", "--destination", "Port 5",
                    "--execute", "--report-dir", directory,
                ])
            self.assertEqual(code, 1)
            results_path = next(Path(directory).glob("*/results.json"))
            entries = json.loads(results_path.read_text())
            self.assertEqual([e["state"] for e in entries], ["failed", "migrated"])
            self.assertFalse(list(Path(directory).glob("*.lock")))
            self.close_logging()
        self.assertCountEqual(visited, ["old", "second"])


class ConcurrentFixtureClient(FixtureClient):
    def __init__(self, count):
        super().__init__()
        template = self.outputs["old"]
        self.outputs = {f"old-{i}": {**template, "id": f"old-{i}", "name": f"Name {i}"}
                        for i in range(count)}
        self.settings = {key: {suffix: {"setting": 7} for suffix in m.TS_PARTS}
                         for key in self.outputs}
        self.lock = threading.Lock()
        self.serial = 0

    def request(self, method, path, body=None):
        time.sleep(0.001)
        with self.lock:
            if method == "POST" and path.split("?")[0] == m.TS:
                self.serial += 1
                new_id = f"new-{self.serial}"
                self.calls.append((method, path, copy.deepcopy(body)))
                self.outputs[new_id] = {"id": new_id, **copy.deepcopy(body)}
                self.settings[new_id] = {suffix: {"setting": 1} for suffix in m.TS_PARTS}
                return copy.deepcopy(self.outputs[new_id])
            return super().request(method, path, body)


class ConcurrencyTests(unittest.TestCase):
    def tearDown(self):
        WorkflowTests.close_logging()

    def test_parallel_full_migrations_have_distinct_ids_and_complete_atomic_journals(self):
        client = ConcurrentFixtureClient(12)
        with tempfile.TemporaryDirectory() as directory, patch.object(m, "Client", return_value=client):
            code = m.main([
                "--username", "user", "--password", "password", "--source", "Port 3",
                "--destination", "Port 5", "--workers", "4", "--execute", "--report-dir", directory,
            ])
            self.assertEqual(code, 0)
            run = next(Path(directory).glob("*/results.json")).parent
            entries = json.loads((run / "results.json").read_text())
            self.assertEqual(len(entries), 12)
            self.assertEqual(len({e["new_id"] for e in entries}), 12)
            self.assertTrue(all(e["state"] == "migrated" for e in entries))
            journals = list((run / "journals").glob("*.json"))
            self.assertEqual(len(journals), 12)
            by_id = {e["output"]["id"]: e for e in entries}
            for path in journals:
                data = json.loads(path.read_text())
                self.assertEqual(data, [by_id[data[0]["output"]["id"]]])
            self.assertFalse(list(run.rglob("*.tmp")))
            summary = json.loads((run / "summary.json").read_text())
            self.assertEqual(summary["workers_effective"], 4)
            self.assertGreater(summary["outputs_per_second"], 0)
            self.assertGreater(len({e["worker"] for e in entries}), 1)
            WorkflowTests.close_logging()
        self.assertEqual(len(client.outputs), 12)
        self.assertTrue(all(v["tags"] == ["Folder with spaces"] and v["interface"] == "Data3"
                            for v in client.outputs.values()))

    def test_hundreds_of_outputs_never_exceed_worker_limit(self):
        lock = threading.Lock()
        active = maximum = finished = 0

        def operation(entry):
            nonlocal active, maximum, finished
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.002)
            with lock:
                active -= 1
                finished += 1

        m.run_batch([{"id": i} for i in range(300)], 4, operation)
        self.assertEqual(finished, 300)
        self.assertEqual(active, 0)
        self.assertEqual(maximum, 4)

    def test_batch_error_cancels_pending_work_and_waits_for_active_workers(self):
        lock = threading.Lock()
        active = finished = 0

        def operation(entry):
            nonlocal active, finished
            if entry["id"] == 0:
                raise m.MigrationError("Stop submission")
            with lock:
                active += 1
            time.sleep(0.02)
            with lock:
                active -= 1
                finished += 1

        with self.assertRaisesRegex(m.MigrationError, "Stop submission"):
            m.run_batch([{"id": i} for i in range(100)], 4, operation)
        self.assertEqual(active, 0)
        self.assertLess(finished, 99)

    def test_duplicate_source_ids_fail_before_workers_or_mutations(self):
        client = FixtureClient()
        original = client.request

        def request(method, path, body=None):
            if path == m.TS:
                output = copy.deepcopy(client.outputs["old"])
                return {"OutputTSs": [output, copy.deepcopy(output)]}
            return original(method, path, body)

        client.request = request
        with tempfile.TemporaryDirectory() as directory, patch.object(m, "Client", return_value=client):
            code = m.main([
                "--username", "user", "--password", "password", "--source", "Port 3",
                "--destination", "Port 5", "--workers", "4", "--execute", "--report-dir", directory,
            ])
            self.assertEqual(code, 2)
            self.assertTrue(all(c[0] == "GET" for c in client.calls))
            WorkflowTests.close_logging()

    def test_shared_authentication_is_single_and_transport_is_per_thread(self):
        client = m.Client("https://device:8443", "user", "secret")
        barrier = threading.Barrier(4)
        openers = []
        auth_calls = []

        def request(method, path, body=None):
            if path == "/api/authenticate":
                auth_calls.append(path)
                time.sleep(0.01)
                return {"token": "shared-token"}
            return {"ok": True}

        def operation(entry):
            barrier.wait(timeout=5)
            openers.append(client.opener)
            self.assertEqual(client.request("GET", "/api/test"), {"ok": True})

        client._request = request
        m.run_batch([{} for _ in range(4)], 4, operation)
        self.assertEqual(len(auth_calls), 1)
        self.assertEqual(len({id(v) for v in openers}), 4)

    def test_simultaneous_401_responses_refresh_only_once(self):
        client = m.Client("https://device:8443", "user", "secret")
        client.token, client.token_at = "old-token", time.monotonic()
        barrier = threading.Barrier(4)
        local = threading.local()
        auth_calls = []

        def request(method, path, body=None):
            if path == "/api/authenticate":
                auth_calls.append(path)
                return {"token": "new-token"}
            if not getattr(local, "retried", False):
                local.retried = True
                barrier.wait(timeout=5)
                raise m.APIError(method, path, 401, "Expired")
            return {"ok": True}

        client._request = request

        def operation(entry):
            self.assertEqual(client.request("GET", "/api/test"), {"ok": True})

        m.run_batch([{} for _ in range(4)], 4, operation)
        self.assertEqual(auth_calls, ["/api/authenticate"])

    def test_duplicate_created_id_is_not_adopted_by_second_worker(self):
        client = ConcurrentFixtureClient(0)
        original = client.request

        def request(method, path, body=None):
            if method == "POST":
                return {"id": "duplicate"}
            if path == m.TS:
                return {"OutputTSs": []}
            if path == m.TS + "/duplicate":
                return {"id": "duplicate"}
            return original(method, path, body)

        client.request = request
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "journals").mkdir()
            coordinator = m.Migrator(client, m.Schemas(client.swagger), root)
            entries = [{"output": {"id": str(i)}, "state": "planned"} for i in range(2)]
            successes, errors = [], []

            def operation(entry):
                worker = coordinator.worker(entry)
                try:
                    successes.append(worker.create(m.TS, "OutputTSs", {}, entry, "new_id"))
                except m.MigrationError as exc:
                    errors.append(str(exc))

            m.run_batch(entries, 2, operation)
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("existing resource", errors[0])

    def test_deleted_id_reused_by_vdcm_can_be_created_again(self):
        exists = set()
        client = Mock()
        def request(method, path, body=None):
            if method == "POST":
                exists.add("reused")
                return {"id": "reused"}
            if method == "DELETE":
                exists.discard("reused")
                return None
            if path == m.SOURCES:
                return {"Sources": []}
            if path.rpartition("/")[2] in exists:
                return {"id": "reused"}
            raise m.APIError(method, path, 404, "missing")
        client.request.side_effect = request
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.InputMigrator(client, Mock(), Path(directory), verify_timeout=0.001)
            migrator.create(m.SOURCES, "Sources", {}, {}, "new_source_id")
            migrator.delete_resource(m.resource_path(m.SOURCES, "reused"))
            self.assertEqual(migrator.create(m.SOURCES, "Sources", {}, {}, "new_source_id")["id"], "reused")

    def test_input_journal_leaves_snapshots_to_their_own_files(self):
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.InputMigrator(Mock(), Mock(), Path(directory))
            migrator.entries = [{"input": {"id": "a"}, "state": "planned", "snapshot": {"outputs": {"big": 1}}}]
            migrator.checkpoint()
            self.assertEqual(json.loads((Path(directory) / "results.json").read_text()),
                             [{"input": {"id": "a"}, "state": "planned"}])
            self.assertIn("snapshot", migrator.entries[0])

    def test_ids_seeded_from_scan_skip_the_read_and_still_reject_existing_resources(self):
        client = Mock()
        client.request.side_effect = lambda method, path, body=None: {"id": "existing"}
        with tempfile.TemporaryDirectory() as directory:
            migrator = m.InputMigrator(client, Mock(), Path(directory), verify_timeout=0.001)
            migrator.seed_known_ids({m.SOURCES: {"Sources": [{"id": "existing"}]}})
            with self.assertRaisesRegex(m.MigrationError, "existing resource"):
                migrator.create(m.SOURCES, "Sources", {}, {}, "new_source_id")
        self.assertEqual([c.args[:2] for c in client.request.call_args_list],
                         [("POST", m.SOURCES + "?results=true")])


if __name__ == "__main__":
    unittest.main()
