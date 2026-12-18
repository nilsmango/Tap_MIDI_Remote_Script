import ast
import base64
import math
import pathlib
import re
import shutil
import struct
import tempfile
import time
import unittest
import wave
from collections import namedtuple
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

from tap_wave import PCM16MonoWaveReader, decode_pcm_waveform, pcm16_peak


SOURCE = pathlib.Path(__file__).with_name("Tap.py")
PROTOCOL_SOURCE = pathlib.Path(__file__).with_name("tap_protocol.py")
RUNTIME_SOURCE = pathlib.Path(__file__).with_name("tap_runtime.py")
AUTOMATION_SOURCE = pathlib.Path(__file__).with_name("automation.py")
SECRET_VERSION_NUMBER = next(
    ast.literal_eval(node.value)
    for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
    if isinstance(node, ast.Assign)
    and any(
        isinstance(target, ast.Name) and target.id == "secret_version_number"
        for target in node.targets
    )
)


def protocol_registry_namespace():
    wanted_assignments = {
        "TapSysExMessageSpec",
        "TAP_SYSEX_APP_TO_REMOTE_SPECS",
        "TAP_SYSEX_APP_TO_REMOTE",
        "TAP_SYSEX_REMOTE_TO_APP_SPECS",
        "TAP_SYSEX_REMOTE_TO_APP",
    }
    wanted_functions = {"_tap_sysex_spec", "_tap_sysex_registry"}
    body = []
    for node in ast.parse(PROTOCOL_SOURCE.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted_functions:
            body.append(node)
        elif isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in wanted_assignments
                for target in node.targets):
            body.append(node)
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {"namedtuple": namedtuple, "MappingProxyType": MappingProxyType}
    exec(compile(module, str(PROTOCOL_SOURCE), "exec"), namespace)
    return namespace


PROTOCOL_REGISTRY = protocol_registry_namespace()


def automation_state_namespace():
    wanted = {
        "AutomationEvent",
        "AutomationTargetContext",
        "AutomationContextRegistry",
        "AutomationUndoLease",
        "AutomationPencilTransaction",
        "ExactAutomationWriteMode",
        "ExactAutomationWritePhase",
        "ExactAutomationWriteTransaction",
        "LiveAutomationWriter",
        "AutomationTransferCoordinator",
    }
    body = [
        node for node in ast.parse(AUTOMATION_SOURCE.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef) and node.name in wanted
    ]
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {}
    exec(compile(module, str(AUTOMATION_SOURCE), "exec"), namespace)
    return namespace


AUTOMATION_STATE = automation_state_namespace()


def protocol_registry_constants():
    wanted = {
        "SYSEX_APP_TO_REMOTE",
        "SYSEX_REMOTE_TO_APP",
        "CHUNKED_INCOMING_SYSEX_IDS",
        "SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID",
    }
    assignments = [
        node for node in tap_class_node().body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id in wanted
            for target in node.targets
        )
    ]
    class_node = ast.ClassDef(
        name="ProtocolRegistryConstants",
        bases=[],
        keywords=[],
        body=assignments,
        decorator_list=[],
    )
    module = ast.Module(body=[class_node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "MappingProxyType": MappingProxyType,
        **PROTOCOL_REGISTRY,
    }
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace["ProtocolRegistryConstants"]


def tap_class_node():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Tap")


def extracted_method(name):
    node = next(
        node for node in tap_class_node().body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "base64": base64,
        "time": time,
        "math": math,
        "re": re,
        "struct": struct,
        "liveobj_valid": lambda value: value is not None,
        "liveobj_changed": lambda old, new: old is not new,
        "secret_version_number": SECRET_VERSION_NUMBER,
        "PERFORMANCE_DIAGNOSTICS_ENABLED": False,
    }
    namespace.update(PROTOCOL_REGISTRY)
    namespace.update(AUTOMATION_STATE)
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace[name]


def performance_diagnostics_class():
    tree = ast.parse(RUNTIME_SOURCE.read_text(encoding="utf-8"))
    node = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TapPerformanceDiagnostics"
    )
    module = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        "time": time,
        "PERFORMANCE_DIAGNOSTICS_ENABLED": False,
    }
    exec(compile(module, str(RUNTIME_SOURCE), "exec"), namespace)
    return namespace["TapPerformanceDiagnostics"]


TapPerformanceDiagnostics = performance_diagnostics_class()


class AutomationRestoreSupport:
    _active_high_resolution_gestures = frozenset()
    _active_mixer_control_gestures = MappingProxyType({})
    _automation_write_state = extracted_method("_automation_write_state")
    _restore_written_automation = extracted_method("_restore_written_automation")
    _report_written_automation = extracted_method("_report_written_automation")


class AutomationTraceSupport:
    _automation_trace_expected_group = extracted_method(
        "_automation_trace_expected_group"
    )
    _automation_trace_stored_group = extracted_method(
        "_automation_trace_stored_group"
    )

    def _automation_trace(self, transaction, stage, details=""):
        if not hasattr(self, "traces"):
            self.traces = []
        self.traces.append((str(transaction), stage, details))

    def song(self):
        return type("Song", (), {"is_playing": False})()


class SysExHarness(AutomationTraceSupport):
    SYSEX_APP_TO_REMOTE = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
    CHUNKED_INCOMING_SYSEX_IDS = (14, 15, 16, 35, 36, 49, 50, 51, 55, 57, 58, 60, 62, 82, 92, 96)
    SYSEX_CHUNK_INACTIVITY_TIMEOUT = 2.0
    SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 32
    SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID = {}
    handle_sysex = extracted_method("handle_sysex")

    def __init__(self):
        self._sysex_buffers = {}
        self.received = []
        self.logs = []

    def _handle_full_sysex(self, message, _message_spec=None):
        self.received.append(message)

    def _debug_log(self, message):
        self.logs.append(message)


class AutomationTransferTraceHarness:
    SYSEX_APP_TO_REMOTE = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
    AUTOMATION_TRACE_LOGGING_ENABLED = True
    SYSEX_STRING_ESCAPE_CHAR = "\\"
    CHUNKED_INCOMING_SYSEX_IDS = (0x32,)
    SYSEX_CHUNK_INACTIVITY_TIMEOUT = 2.0
    SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 4096
    SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID = {0x32: 4096}
    handle_sysex = extracted_method("handle_sysex")
    _automation_trace = extracted_method("_automation_trace")
    _split_escaped_sysex_fields = extracted_method("_split_escaped_sysex_fields")
    _set_automation_envelope = extracted_method("_set_automation_envelope")
    _handle_automation_diagnostic_trace = extracted_method(
        "_handle_automation_diagnostic_trace"
    )

    def __init__(self):
        self._sysex_buffers = {}
        self._automation_trace_pending_transfer = None
        self.received = []
        self.logs = []

    def _handle_full_sysex(self, message, _message_spec=None):
        self.received.append(message)

    def log_message(self, message):
        self.logs.append(message)

    def _debug_log(self, _message):
        pass


class WideIndexHarness:
    extract_values_from_sysex_message = extracted_method("extract_values_from_sysex_message")
    _from_3_7bit_magnitude = extracted_method("_from_3_7bit_magnitude")
    _decode_wide_index_message = extracted_method("_decode_wide_index_message")


class GeneratedShapeHarness:
    AUTOMATION_REPEATING_PATTERN_MAX_EXPANDED_EVENTS = 262144
    _from_3_7bit_magnitude = extracted_method("_from_3_7bit_magnitude")
    _generated_automation_uint7_le = extracted_method(
        "_generated_automation_uint7_le"
    )
    _generated_automation_double = extracted_method(
        "_generated_automation_double"
    )
    _generated_automation_wire_checksum = extracted_method(
        "_generated_automation_wire_checksum"
    )
    _generated_automation_append_node = extracted_method(
        "_generated_automation_append_node"
    )
    _generated_automation_append_cycle = extracted_method(
        "_generated_automation_append_cycle"
    )
    _generated_automation_random_value = extracted_method(
        "_generated_automation_random_value"
    )
    _generated_automation_cubic = extracted_method(
        "_generated_automation_cubic"
    )
    _generated_automation_split = extracted_method(
        "_generated_automation_split"
    )
    _generated_automation_clip_nodes = extracted_method(
        "_generated_automation_clip_nodes"
    )
    _generated_automation_nodes = extracted_method(
        "_generated_automation_nodes"
    )
    _generated_automation_compact_entry = extracted_method(
        "_generated_automation_compact_entry"
    )
    _automation_payload_checksum = extracted_method(
        "_automation_payload_checksum"
    )
    _automation_step_id = extracted_method("_automation_step_id")
    _automation_step_order = extracted_method("_automation_step_order")
    _automation_step_tuple = extracted_method("_automation_step_tuple")
    _automation_step_entry = extracted_method("_automation_step_entry")
    _automation_wire_domain = extracted_method("_automation_wire_domain")


class NoteCodecHarness:
    NOTE_FLAG_MUTE = 0x01
    NOTE_FLAG_NEGATIVE_START = 0x02
    NOTE_FLAG_NEGATIVE_DURATION = 0x04
    NOTE_FLAG_NEGATIVE_VELOCITY_DEVIATION = 0x08
    _note_record_flags = extracted_method("_note_record_flags")


class SelectedClipSnapshotHarness:
    SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 240
    SELECTED_CLIP_IDENTICAL_SNAPSHOT_INTERVAL = 0.05
    send_selected_clip_notes = extracted_method("_send_selected_clip_notes_now")

    def __init__(self):
        self.seq_status = True
        self._selected_clip_update_pending_notes = False
        self._last_selected_clip_notes_signature = None
        self._last_selected_clip_notes_sent_at = 0.0
        self.sent = []

    def _selected_clip_updates_are_suppressed(self):
        return False

    def song(self):
        view = type("View", (), {"highlighted_clip_slot": None})()
        return type("Song", (), {"view": view})()

    def _send_midi(self, message):
        self.sent.append(message)

    def _send_tap_midi(self, message):
        self._send_midi(message)


class SelectedClipInvalidationHarness:
    _invalidate_selected_clip = extracted_method("_invalidate_selected_clip")
    _flush_selected_clip_updates = extracted_method("_flush_selected_clip_updates")
    _begin_selected_clip_update_batch = extracted_method("_begin_selected_clip_update_batch")
    _end_selected_clip_update_batch = extracted_method("_end_selected_clip_update_batch")
    _invalidate_deferred_remote_refreshes = extracted_method(
        "_invalidate_deferred_remote_refreshes"
    )

    def __init__(self):
        self._selected_clip_dirty_fields = set()
        self._selected_clip_flush_scheduled = False
        self._selected_clip_update_suppression_depth = 0
        self._selected_clip_update_pending_metadata = False
        self._selected_clip_update_pending_notes = False
        self._remote_refresh_generation = 0
        self._remote_state_flush_scheduled = False
        self.scheduled = []
        self.sent = []

    def schedule_message(self, ticks, callback):
        self.scheduled.append((ticks, callback))

    def _selected_clip_updates_are_suppressed(self):
        return self._selected_clip_update_suppression_depth > 0

    def _send_audio_clip_state(self):
        self.sent.append("audio")

    def _send_selected_clip_metadata_now(self):
        self.sent.append("metadata")

    def _send_selected_clip_notes_now(self):
        self.sent.append("notes")


class RemoteStateInvalidationHarness:
    _queue_remote_state_flush = extracted_method("_queue_remote_state_flush")
    _flush_remote_state_updates = extracted_method("_flush_remote_state_updates")
    _mark_group_state_dirty = extracted_method("_mark_group_state_dirty")
    _invalidate_deferred_remote_refreshes = extracted_method(
        "_invalidate_deferred_remote_refreshes"
    )

    def __init__(self):
        self._remote_state_flush_scheduled = False
        self._remote_refresh_generation = 0
        self._track_simpler_slice_dirty = True
        self._group_state_dirty = False
        self.mixer_status = False
        self.scheduled = []
        self.sent = []

    def schedule_message(self, ticks, callback):
        self.scheduled.append((ticks, callback))

    def _send_track_simpler_slice_state(self):
        self._track_simpler_slice_dirty = False
        self.sent.append("simpler")

    def _send_group_fold_states_if_changed(self):
        self.sent.append("groups")

    def _set_up_mixer_controls(self):
        self.sent.append("mixer")


class NestedTopologyHarness:
    _sync_selected_track_device_topology_listener = extracted_method(
        "_sync_selected_track_device_topology_listener"
    )
    _remove_selected_track_device_topology_listener = extracted_method(
        "_remove_selected_track_device_topology_listener"
    )
    _on_selected_track_device_topology_changed = extracted_method(
        "_on_selected_track_device_topology_changed"
    )
    _queue_selected_track_device_topology_refresh = extracted_method(
        "_queue_selected_track_device_topology_refresh"
    )

    class Subject:
        def __init__(self, **values):
            self.listeners = {}
            for key, value in values.items():
                setattr(self, key, value)

        def __getattr__(self, name):
            if name.startswith("add_") and name.endswith("_listener"):
                property_name = name[4:-9]
                return lambda listener: self.listeners.__setitem__(property_name, listener)
            if name.startswith("remove_") and name.endswith("_listener"):
                property_name = name[7:-9]
                return lambda _listener: self.listeners.pop(property_name, None)
            if name.endswith("_has_listener"):
                property_name = name[:-13]
                return lambda listener: self.listeners.get(property_name) == listener
            raise AttributeError(name)

    def __init__(self):
        simpler = self.Subject(chains=())
        self.chain = self.Subject(devices=(simpler,))
        self.rack = self.Subject(chains=(self.chain,), can_have_drum_pads=False)
        self.track = self.Subject(devices=(self.rack,))
        self._song = type("Song", (), {
            "view": type("View", (), {"selected_track": self.track})()
        })()
        self._selected_track_device_topology_track = None
        self._selected_track_device_topology_listener = None
        self._selected_track_device_topology_bindings = []
        self._selected_track_device_topology_refresh_scheduled = False
        self.invalidated = 0
        self.queued = 0
        self.topology_queued = 0

    def song(self):
        return self._song

    def _get_selected_drum_pad(self, _device):
        return None

    def _invalidate_track_sliced_simpler(self):
        self.invalidated += 1

    def _queue_remote_state_flush(self):
        self.queued += 1

    def _queue_selected_track_device_topology_refresh(self):
        self.topology_queued += 1


class PlayingNoteFeedbackHarness:
    CLIP_PLAYING_STATUS_CC = 70
    CLIP_PLAYING_STATUS_CHANNEL = 11
    _flush_playing_note_feedback = extracted_method("_flush_playing_note_feedback")
    _playing_note_feedback_changes = extracted_method("_playing_note_feedback_changes")
    _check_clip_playing_status = extracted_method("_check_clip_playing_status")

    def __init__(self, slots=()):
        self.currently_playing_notes = [False] * 128
        self.current_clip_notes = [(36, 0.0, 1.0)]
        self.last_playing_position = 1.0
        self.seq_clip_playing_status = 0
        self.note_offs = []
        self.cc_messages = []
        highlighted = slots[0] if slots else type("Slot", (), {"is_playing": False})()
        selected_track = type("Track", (), {"clip_slots": list(slots)})()
        view = type("View", (), {
            "selected_track": selected_track,
            "highlighted_clip_slot": highlighted,
        })()
        self._song = type("Song", (), {"view": view})()

    def song(self):
        return self._song

    def send_note_off(self, note_number, channel, velocity):
        self.note_offs.append((note_number, channel, velocity))

    def send_cc(self, cc_number, channel, value):
        self.cc_messages.append((cc_number, channel, value))


class AutomationPencilMergeHarness:
    _automation_step_id = extracted_method("_automation_step_id")
    _automation_step_order = extracted_method("_automation_step_order")
    _automation_step_tuple = extracted_method("_automation_step_tuple")
    _automation_sort_key = extracted_method("_automation_sort_key")
    _automation_sorted_steps = extracted_method("_automation_sorted_steps")
    _merge_incremental_automation_pencil_point = extracted_method("_merge_incremental_automation_pencil_point")


class AutomationPencilWriterHarness:
    _write_incremental_automation_pencil_interval = extracted_method("_write_incremental_automation_pencil_interval")

    def __init__(self):
        self.neutralized = []
        self.logs = []

    def _decoupled_automation_info(self, _clip, _parameter):
        return None

    def _automation_envelope_supports_point_events(self, _envelope):
        return False

    def _neutralize_automation_span(self, _envelope, _parameter, start, end, value):
        self.neutralized.append((start, end, value))

    def _parameter_target_value_from_normalized(self, _parameter, value):
        return value

    def _debug_log(self, message):
        self.logs.append(message)


class NoteTransferHarness:
    clip_length_trick = 110.0
    _handle_note_transfer_command = extracted_method("_handle_note_transfer_command")
    _from_3_7bit_magnitude = extracted_method("_from_3_7bit_magnitude")
    _from_5_7bit_bytes = extracted_method("_from_5_7bit_bytes")

    def __init__(self, clip):
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        track = type("Track", (), {"clip_slots": [slot]})()
        self._song = type("Song", (), {"tracks": [track]})()
        self.results = []
        self.logs = []

    def song(self):
        return self._song

    _mutator_allows_source_note_time = extracted_method("_mutator_allows_source_note_time")

    def _mutator_source_note_range(self, _clip):
        return None

    def _send_note_add_result(self, transaction_id, success, error_code, note_ids):
        self.results.append((transaction_id, success, error_code, list(note_ids)))

    def _debug_log(self, message):
        self.logs.append(message)


def note_transfer_message(operation, transaction_id, destination_ms, note_ids):
    def wide(value):
        return [(value >> 14) & 0x7F, (value >> 7) & 0x7F, value & 0x7F]

    def note_id(value):
        return [(value >> (shift * 7)) & 0x7F for shift in range(5)]

    flags = (1 if operation == "move" else 0) | (2 if destination_ms < 0 else 0)
    payload = (
        [flags]
        + wide(transaction_id)
        + wide(0)
        + wide(0)
        + wide(abs(destination_ms))
        + wide(len(note_ids))
        + [byte for value in note_ids for byte in note_id(value)]
    )
    return [0xF0, 0x5C, *payload, 0xF7]


class FlinColumnHarness:
    _handle_flin_command = extracted_method("_handle_flin_command")

    def __init__(self):
        self.column = {"page": 0, "id": 3, "active": False}
        self.info = {"columns": [self.column]}
        clip = type("Clip", (), {"is_midi_clip": True})()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        self._song = type("Song", (), {"view": type("View", (), {"highlighted_clip_slot": slot})()})()
        self.saved = False

    def song(self):
        return self._song

    def _flin_info(self, _clip):
        return self.info

    def _flin_column_for_page(self, _info, page, column_index):
        return self.column if page == 0 and column_index == 3 else None

    def _save_flin_info_to_name(self, _clip, _info):
        self.saved = True

    def _invalidate_selected_clip(self, *_fields, **_options):
        pass

    def _debug_log(self, message):
        raise AssertionError(message)


class FlinTimingHarness:
    _flin_quantum_beats = extracted_method("_flin_quantum_beats")
    _flin_note_quantization_beats = extracted_method("_flin_note_quantization_beats")
    _flin_quantized_note_start = extracted_method("_flin_quantized_note_start")
    _flin_note_starts = extracted_method("_flin_note_starts")
    _flin_beats_per_bar = extracted_method("_flin_beats_per_bar")
    _flin_period_ticks_for_rows = extracted_method("_flin_period_ticks_for_rows")


class FlinProtocolHarness:
    FLIN_NAME_MARKER_RE = re.compile(r"\s*\[TapFlin:v2\|([^\]]*)\]")
    _flin_info_from_name = extracted_method("_flin_info_from_name")
    _flin_marker = extracted_method("_flin_marker")
    _flin_settings_from_payload = extracted_method("_flin_settings_from_payload")


class EQ8VisualizationHarness:
    _selected_eq8_visualization_channel = extracted_method(
        "_selected_eq8_visualization_channel"
    )
    _eq8_visualization_parameter = extracted_method(
        "_eq8_visualization_parameter"
    )
    _eq8_visualization_byte = extracted_method("_eq8_visualization_byte")
    _eq8_visualization_payload = extracted_method("_eq8_visualization_payload")
    _finish_eq8_visualization_edit = extracted_method(
        "_finish_eq8_visualization_edit"
    )
    _handle_eq8_visualization_edit = extracted_method(
        "_handle_eq8_visualization_edit"
    )

    def __init__(self, channel="B"):
        class Parameter:
            def __init__(self, name, value):
                self.name = name
                self.value = value
                self.min = 0.0
                self.max = 1.0

        parameters = []
        for band in range(1, 9):
            parameters.extend((
                Parameter("{} Filter On {}".format(band, channel), 0.0 if band == 5 else 1.0),
                Parameter("{} Filter Type {}".format(band, channel), float(band - 1) / 7.0),
                Parameter("{} Frequency {}".format(band, channel), float(band) / 10.0),
                Parameter("{} Gain {}".format(band, channel), 0.5),
                Parameter("{} Q {}".format(band, channel), 0.25),
            ))
        parameters.append(Parameter("Scale", 0.75))

        self.selected_device = type(
            "Device", (), {"class_name": "Eq8", "parameters": tuple(parameters)}
        )()

        class Component:
            def __init__(self, device):
                self.device = device

            def _parameter_by_names(self, *names):
                return next(
                    (parameter for parameter in self.device.parameters if parameter.name in names),
                    None,
                )

        self._device = Component(self.selected_device)
        self.parameters = parameters
        self.current_parameters = [
            next(parameter for parameter in parameters if parameter.name == "1 Frequency {}".format(channel))
        ] + [None] * 7
        self._eq8_visualization_channel = None
        self._eq8_visualization_edit_keys = set()
        self._eq8_visualization_edit_undo_started = False
        self.undo_begins = 0
        self.undo_ends = 0

    def _selected_device(self):
        return self.selected_device

    def _current_connected_parameter_for_control(self, control_index, _selected_device):
        return self.current_parameters[control_index]

    def _parameter_normalized_value(self, parameter):
        return (parameter.value - parameter.min) / (parameter.max - parameter.min)

    def _parameter_target_value_from_normalized(self, parameter, normalized):
        return parameter.min + normalized * (parameter.max - parameter.min)

    def extract_values_from_sysex_message(self, message):
        return list(message[2:-1])

    def _begin_undo_step(self):
        self.undo_begins += 1
        return True

    def _end_undo_step(self, started):
        if started:
            self.undo_ends += 1


class TransportTests(unittest.TestCase):
    def test_automation_event_is_tuple_compatible_and_named(self):
        event_type = AUTOMATION_STATE["AutomationEvent"]
        legacy = event_type(1.0, 0.125, 0.4, 0.0, 7, 2)
        exact = event_type(
            1.0, 0.125, 0.4, 0.0, 7, 2, True,
            0.1, 0.2, 0.8, 0.9
        )

        self.assertIsInstance(legacy, tuple)
        self.assertEqual(len(legacy), 6)
        self.assertEqual(legacy.event_id, 7)
        self.assertFalse(legacy.uses_exact_controls)
        self.assertEqual(legacy.control_x1, 0.5)
        self.assertEqual(len(exact), 11)
        self.assertTrue(exact.uses_exact_controls)
        self.assertEqual(exact[7:11], (0.1, 0.2, 0.8, 0.9))

    def test_automation_context_registry_owns_tokens_expiry_and_limit(self):
        registry_type = AUTOMATION_STATE["AutomationContextRegistry"]
        context_type = AUTOMATION_STATE["AutomationTargetContext"]
        registry = registry_type()
        first = registry.create()
        second = registry.create()
        self.assertIsInstance(first, context_type)
        self.assertEqual(first["token"], "00000001")
        self.assertEqual(second["token"], "00000002")

        first["last_activity"] = 1.0
        second["last_activity"] = 9.0
        registry.expire(now=10.0, maximum_age=5.0)
        self.assertNotIn("00000001", registry)
        self.assertIn("00000002", registry)

        third = registry.create()
        third["last_activity"] = 10.0
        registry.trim(1)
        self.assertEqual(tuple(registry), (third["token"],))

    def test_automation_writer_keeps_the_two_settle_modes_distinct(self):
        transaction_type = AUTOMATION_STATE["ExactAutomationWriteTransaction"]
        mode = AUTOMATION_STATE["ExactAutomationWriteMode"]
        phase = AUTOMATION_STATE["ExactAutomationWritePhase"]
        writer = AUTOMATION_STATE["LiveAutomationWriter"]()
        streamed = transaction_type(mode.STREAMED_TWO_PASS, {})
        batched = transaction_type(mode.BATCHED_FULL, {})

        self.assertNotEqual(streamed.mode, batched.mode)
        self.assertEqual(streamed.phase, phase.WRITING)
        writer.begin(streamed)
        writer.finish(streamed)
        self.assertEqual(streamed.phase, phase.COMPLETED)
        writer.begin(batched)
        writer.finish(batched, failed=True)
        self.assertEqual(batched.phase, phase.FAILED)

    def test_automation_undo_lease_closes_once(self):
        lease_type = AUTOMATION_STATE["AutomationUndoLease"]

        class Owner:
            def __init__(self):
                self.begin_count = 0
                self.end_count = 0

            def _begin_undo_step(self):
                self.begin_count += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_count += 1

        owner = Owner()
        lease = lease_type()
        self.assertTrue(lease.begin(owner))
        self.assertTrue(lease.begin(owner))
        lease.close(owner)
        lease.close(owner)
        self.assertEqual(owner.begin_count, 1)
        self.assertEqual(owner.end_count, 1)

    def test_direction_specific_sysex_registries_are_complete_unique_and_immutable(self):
        app_specs = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE_SPECS"]
        app_registry = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
        remote_specs = PROTOCOL_REGISTRY["TAP_SYSEX_REMOTE_TO_APP_SPECS"]
        remote_registry = PROTOCOL_REGISTRY["TAP_SYSEX_REMOTE_TO_APP"]
        expected_app_ids = {
            0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10,
            0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x23,
            0x24, 0x25, 0x26, 0x27, 0x28, 0x2B, 0x2C, 0x2D, 0x2E,
            0x2F, 0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36,
            0x37, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E,
            0x43, 0x45, 0x46, 0x47, 0x4B, 0x4F, 0x52, 0x54,
            0x55, 0x58, 0x5A, 0x5C, 0x60, 0x62, 0x65,
        }
        expected_remote_ids = {
            0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08,
            0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11,
            0x12, 0x13, 0x17, 0x18, 0x28, 0x29, 0x2A, 0x2B,
            0x2D, 0x30, 0x31, 0x3B, 0x3E, 0x41, 0x42, 0x44,
            0x47, 0x48, 0x49, 0x4A, 0x4C, 0x4D, 0x4E, 0x50,
            0x51, 0x53, 0x55, 0x56, 0x57, 0x58, 0x5B, 0x5D, 0x60,
            0x61, 0x64, 0x6D, 0x7D,
        }

        self.assertEqual(len(app_specs), len(app_registry))
        self.assertEqual(len(remote_specs), len(remote_registry))
        self.assertEqual(set(app_registry), expected_app_ids)
        self.assertEqual(set(remote_registry), expected_remote_ids)
        self.assertEqual(
            {spec.route for spec in app_specs},
            {spec.route for spec in app_registry.values()},
        )
        self.assertEqual(len({spec.route for spec in app_specs}), len(app_specs))
        self.assertEqual(len({spec.route for spec in remote_specs}), len(remote_specs))
        self.assertTrue(all(
            key == spec.manufacturer_id
            for key, spec in app_registry.items()
        ))
        self.assertTrue(all(not spec.includes_remote_device_byte for spec in app_specs))
        self.assertTrue(all(spec.includes_remote_device_byte for spec in remote_specs))
        with self.assertRaises(TypeError):
            app_registry[0x7F] = app_specs[0]

    def test_sysex_chunking_and_assembled_limits_are_derived_from_registry(self):
        constants = protocol_registry_constants()
        specs = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE_SPECS"]
        expected_chunked = tuple(
            spec.manufacturer_id for spec in specs
            if spec.framing in ("chunkedText", "chunkedBinary", "chunkedMixed")
        )
        expected_limits = {
            spec.manufacturer_id: spec.maximum_assembled_bytes
            for spec in specs
            if spec.framing in ("chunkedText", "chunkedBinary", "chunkedMixed")
            and spec.maximum_assembled_bytes is not None
        }

        self.assertEqual(constants.CHUNKED_INCOMING_SYSEX_IDS, expected_chunked)
        self.assertEqual(dict(constants.SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID), expected_limits)
        self.assertEqual(set(expected_chunked), {
            0x0E, 0x0F, 0x10, 0x23, 0x24, 0x31, 0x32, 0x33,
            0x37, 0x39, 0x3A, 0x3C, 0x3E, 0x52, 0x58, 0x5C, 0x60,
        })
        self.assertEqual(expected_limits[0x58], 65536)
        self.assertEqual(expected_limits[0x32], 1048576)
        self.assertEqual(expected_limits[0x5C], 524288)

    def test_overloaded_sysex_ids_remain_direction_specific(self):
        app = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
        remote = PROTOCOL_REGISTRY["TAP_SYSEX_REMOTE_TO_APP"]
        expected = {
            0x0E: ("addNotes", "selectedClipMetadata"),
            0x0F: ("removeNotes", "selectedClipPlayingPosition"),
            0x10: ("modifyNotes", "selectedClip"),
            0x28: ("mixerControl", "deviceParameterLiveValue"),
            0x31: ("requestAutomationEnvelope", "automationEnvelope"),
            0x3E: ("flin", "browserSearchProgress"),
            0x47: ("setClipPositionFeedback", "clipPlayingPositions"),
            0x55: ("wideSession", "clipSlotDelta"),
            0x58: ("setSceneName", "sceneNames"),
            0x60: ("grooveEdit", "groovePool"),
        }
        for manufacturer_id, routes in expected.items():
            self.assertEqual(app[manufacturer_id].route, routes[0])
            self.assertEqual(remote[manufacturer_id].route, routes[1])

    def test_scene_names_hide_follow_action_storage_and_preserve_utf8(self):
        class Scene:
            def __init__(self, name):
                self.name = name
                self.tempo_enabled = False
                self.tempo = -1
                self.time_signature_enabled = False
                self.time_signature_numerator = -1
                self.time_signature_denominator = -1

        class Harness:
            FOLLOW_ACTION_NAME_MARKER_RE = re.compile(
                r"\s*\[TapFA:v1\|([^\]]*)\]"
            )
            _strip_follow_action_name_marker = extracted_method(
                "_strip_follow_action_name_marker"
            )
            _send_scene_names = extracted_method("_send_scene_names")

            def __init__(self):
                self._song = type("Song", (), {"scenes": (
                    Scene("Intro [TapFA:v1|1|100|next||none|]"),
                    Scene("Dröp, Main"),
                )})()
                self._song.scenes[1].tempo_enabled = True
                self._song.scenes[1].tempo = 128.5
                self._song.scenes[1].time_signature_enabled = True
                self._song.scenes[1].time_signature_numerator = 7
                self._song.scenes[1].time_signature_denominator = 8
                self.sent = []

            def song(self):
                return self._song

            def _send_sys_ex_message(self, payload, manufacturer_id):
                self.sent.append((payload, manufacturer_id))

        harness = Harness()
        harness._send_scene_names()
        expected = "SW50cm8=:-1:-1:-1,RHLDtnAsIE1haW4=:128.5:7:8"
        self.assertEqual(harness.sent, [(expected, 0x58)])

    def test_scene_rename_preserves_hidden_follow_action_marker(self):
        marker = "[TapFA:v1|2|75|next||stop|]"

        class Scene:
            def __init__(self, name):
                self.name = name

        class Harness:
            FOLLOW_ACTION_NAME_MARKER_RE = re.compile(
                r"\s*\[TapFA:v1\|([^\]]*)\]"
            )
            _follow_action_payload_bytes = extracted_method(
                "_follow_action_payload_bytes"
            )
            _strip_follow_action_name_marker = extracted_method(
                "_strip_follow_action_name_marker"
            )
            _set_scene_name = extracted_method("_set_scene_name")

            def __init__(self):
                self.scenes = [Scene("Intro"), Scene("Drop " + marker)]
                self._song = type("Song", (), {"scenes": self.scenes})()
                self.send_count = 0

            def song(self):
                return self._song

            def _send_scene_names(self):
                self.send_count += 1

            def _debug_log(self, message):
                self.last_error = message

        harness = Harness()
        payload = "1|N|".encode("ascii") + base64.b64encode("Néw|Name".encode("utf-8"))
        harness._set_scene_name([0xF0, 0x58, 0x01] + list(payload) + [0xF7])

        self.assertFalse(hasattr(harness, "last_error"), getattr(harness, "last_error", ""))

        self.assertEqual(harness.scenes[1].name, "Néw|Name " + marker)
        self.assertEqual(harness.send_count, 1)

        harness._set_scene_name([0xF0, 0x58, 0x01] + list(b"1|N|!") + [0xF7])
        self.assertEqual(harness.scenes[1].name, "Néw|Name " + marker)
        self.assertEqual(harness.send_count, 1)

    def test_scene_tempo_and_signature_edits_validate_and_refresh(self):
        class Scene:
            tempo_enabled = False
            time_signature_enabled = False
            tempo = -1
            time_signature_numerator = -1
            time_signature_denominator = -1

        class Harness:
            _follow_action_payload_bytes = extracted_method("_follow_action_payload_bytes")
            _set_scene_name = extracted_method("_set_scene_name")

            def __init__(self):
                self.scene = Scene()
                self._song = type("Song", (), {"scenes": [self.scene]})()
                self.refreshes = 0

            def song(self):
                return self._song

            def _send_scene_names(self):
                self.refreshes += 1

            def _debug_log(self, message):
                self.last_error = message

        harness = Harness()
        def send(payload):
            harness._set_scene_name([0xF0, 0x58, 0x01] + list(payload.encode("ascii")) + [0xF7])

        send("0|T|128.5")
        send("0|S|7|8")
        self.assertTrue(harness.scene.tempo_enabled)
        self.assertEqual(harness.scene.tempo, 128.5)
        self.assertTrue(harness.scene.time_signature_enabled)
        self.assertEqual((harness.scene.time_signature_numerator, harness.scene.time_signature_denominator), (7, 8))
        self.assertEqual(harness.refreshes, 2)
        send("0|S|7|3")
        send("0|T|1000")
        self.assertEqual(harness.refreshes, 2)
        send("0|T|-1")
        send("0|S|-1|-1")
        self.assertFalse(harness.scene.tempo_enabled)
        self.assertFalse(harness.scene.time_signature_enabled)
        self.assertEqual(harness.refreshes, 4)

    def test_scene_property_listeners_coalesce_and_are_removed(self):
        class Scene:
            def __init__(self):
                self.listeners = {}

            def __getattr__(self, name):
                if name.startswith("add_") and name.endswith("_listener"):
                    property_name = name[4:-9]
                    return lambda listener: self.listeners.setdefault(property_name, set()).add(listener)
                if name.startswith("remove_") and name.endswith("_listener"):
                    property_name = name[7:-9]
                    return lambda listener: self.listeners[property_name].remove(listener)
                if name.endswith("_has_listener"):
                    property_name = name[:-13]
                    return lambda listener: listener in self.listeners.get(property_name, set())
                raise AttributeError(name)

        class Harness:
            _on_scene_property_changed = extracted_method("_on_scene_property_changed")
            _ensure_scene_property_listeners = extracted_method("_ensure_scene_property_listeners")
            _remove_scene_property_listeners = extracted_method("_remove_scene_property_listeners")
            was_initialized = True

            def __init__(self):
                self._scene_property_listeners = {}
                self._scene_metadata_refresh_scheduled = False
                self.callbacks = []
                self.sent = 0

            def schedule_message(self, ticks, callback):
                self.callbacks.append(callback)

            def _send_scene_names(self):
                self.sent += 1

        harness = Harness()
        scene = Scene()
        harness._ensure_scene_property_listeners(1, scene)
        self.assertEqual(len(scene.listeners), 5)
        for listener in scene.listeners["tempo"]:
            listener()
            listener()
        self.assertEqual(len(harness.callbacks), 1)
        harness.callbacks.pop()()
        self.assertEqual(harness.sent, 1)
        harness._remove_scene_property_listeners(1)
        self.assertTrue(all(not listeners for listeners in scene.listeners.values()))

    def test_mixer_gesture_groups_all_values_into_one_undo(self):
        class Parameter:
            min = 0.0
            max = 1.0

            def __init__(self):
                self.value = 0.25
                self.begin_count = 0
                self.end_count = 0

            def begin_gesture(self):
                self.begin_count += 1

            def end_gesture(self):
                self.end_count += 1

        class Harness:
            _handle_mixer_control = extracted_method("_handle_mixer_control")
            _finish_mixer_control_gesture = extracted_method("_finish_mixer_control_gesture")

            def __init__(self):
                self.parameter = Parameter()
                self._active_mixer_control_gestures = {}
                self.undo_begins = 0
                self.undo_ends = 0

            def _mixer_parameter_for_control(self, midi_channel, cc):
                return self.parameter if (midi_channel, cc) == (5, 7) else None

            def _begin_undo_step(self):
                self.undo_begins += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.undo_ends += 1

            _parameter_target_value_from_normalized = extracted_method("_parameter_target_value_from_normalized")

            def _parameter_is_tap_virtual(self, _):
                return False

        harness = Harness()
        harness._handle_mixer_control([0xF0, 0x28, 5, 7, 20, 0xF7])
        harness._handle_mixer_control([0xF0, 0x28, 0x15, 7, 0xF7])
        harness._handle_mixer_control([0xF0, 0x28, 5, 7, 64, 0xF7])
        harness._handle_mixer_control([0xF0, 0x28, 5, 7, 100, 0xF7])
        harness._handle_mixer_control([0xF0, 0x28, 0x25, 7, 0xF7])
        harness._handle_mixer_control([0xF0, 0x28, 0x25, 7, 0xF7])

        self.assertEqual(SECRET_VERSION_NUMBER, 63)
        self.assertAlmostEqual(harness.parameter.value, 100.0 / 127.0)
        self.assertEqual(harness.parameter.begin_count, 1)
        self.assertEqual(harness.parameter.end_count, 1)
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 1))
        self.assertEqual(harness._active_mixer_control_gestures, {})

    def test_direct_dial_validation_and_interleaved_mixer_gestures(self):
        class Harness(SysExHarness):
            _handle_full_sysex = extracted_method("_handle_full_sysex")
            _set_device_control_high_resolution = extracted_method("_set_device_control_high_resolution")
            _device_controls = tuple(range(8))

            def song(self):
                return type("Song", (), {"view": type("View", (), {"selected_track": 1})()})()

            def _track_midi_control_entry_for_kind(self, kind, track):
                return kind

            def _set_track_midi_control_normalized_value(self, entry, value, track):
                self.received.append((entry, value, track))

            def _handle_mixer_control(self, message):
                self.received.append(message)

        harness = Harness()
        harness.handle_sysex([0xF0, 60, 36, 65, 0xF7])
        start = [0xF0, 0x27, 0x63, 127, 127, 0xF7]
        for bad in [start[:-2] + [0xF7], start[:-1] + [0, 0xF7]]:
            harness.handle_sysex(bad)
        harness.handle_sysex([0xF0, 0x27, 0, 4, 3, 127, 127, 0xF7])
        harness.handle_sysex([0xF0, 0x27, 0x68, 0xF7])
        for index, value in [(2, 128), (3, 128), (4, -1)]:
            bad = start.copy()
            bad[index] = value
            harness.handle_sysex(bad)
        self.assertEqual(harness.received, [])
        self.assertEqual(harness.logs, [])
        harness.handle_sysex(start)
        mixer = [0xF0, 0x28, 0x15, 7, 0xF7]
        harness.handle_sysex(mixer)
        self.assertEqual(harness.received, [("mod_wheel", 1.0, 1), mixer])
        self.assertEqual(harness._sysex_buffers[60]["bytes"], [65])

    def test_feedback_throttles_before_mapping_but_never_skips_cc_or_forced_display(self):
        class Parameter:
            reads = 0
            min = -1.0
            max = 1.0

            @property
            def value(self):
                self.reads += 1
                return 0.5

            def str_for_value(self, raw):
                return str(raw)

        class Harness:
            _send_parameter_feedback = extracted_method("_send_parameter_feedback")
            _parameter_normalized_value_from_raw = extracted_method("_parameter_normalized_value_from_raw")
            _parameter_display_value = extracted_method("_parameter_display_value")
            _format_display_value_numbers = staticmethod(str)
            _send_live_dial_value = extracted_method("_send_live_dial_value")
            _sanitize_sysex_text = staticmethod(str)
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 240
            PARAMETER_DISPLAY_FEEDBACK_INTERVAL = 1.0
            _last_parameter_display_feedback_times = {2: time.monotonic()}
            _last_sent_parameter_displays = {}
            _last_sent_parameter_normalized_values = {}
            _last_sent_parameter_cc_values = {}
            mappings = 0
            sent = []

            def _is_current_parameter_for_control(self, index, parameter):
                self.mappings += 1
                return parameter is current

            def send_cc(self, cc, channel, value):
                self.sent.append((cc, channel, value))

            def _send_tap_midi(self, message):
                self.sent.append(message)

        current, stale, harness = Parameter(), Parameter(), Harness()
        harness._send_parameter_feedback(2, current, throttle_display=True)
        self.assertEqual((harness.mappings, current.reads), (0, 0))
        harness._send_parameter_feedback(2, current, send_cc=True, throttle_display=True)
        self.assertEqual(harness.sent, [(74, 8, 95)])
        harness._send_parameter_feedback(2, stale, force_display=True)
        harness._send_parameter_feedback(2, current, send_cc=True, throttle_display=True, force_display=True)
        self.assertEqual(harness.sent, [(74, 8, 95), (0xF0, 0x28, 1, 0x42, 75, 48, 46, 53, 0xF7)])
        self.assertEqual((harness.mappings, current.reads, stale.reads), (3, 2, 0))

    def test_parameter_gesture_uses_step_count_without_formatting_options(self):
        class Options:
            def __len__(self):
                return 5

            def __iter__(self):
                raise AssertionError("labels not needed for a drag")

        class Parameter:
            min = -5.0
            max = 5.0
            is_quantized = True
            value_items = Options()

        class Harness:
            _parameter_target_value_from_normalized = extracted_method("_parameter_target_value_from_normalized")
            virtual = False

            def _parameter_is_tap_virtual(self, parameter):
                return self.virtual

        harness, parameter = Harness(), Parameter()
        target = harness._parameter_target_value_from_normalized
        self.assertEqual(target(parameter, 0.625), 2.5)
        parameter.is_quantized = False
        self.assertEqual(target(parameter, 0.625), 1.25)
        harness.virtual = True
        self.assertEqual(target(parameter, 0.625), 2.5)
        parameter.is_quantized = True
        parameter.value_items = ()
        self.assertEqual(target(parameter, 0.625), 1)
        parameter.max = parameter.min
        self.assertIsNone(target(parameter, 0.625, skip_fixed=True))
        self.assertEqual(target(parameter, 0.625), -5.0)

    def test_meter_subscriptions_follow_track_identity_and_reject_delayed_callbacks(self):
        class Track:
            has_audio_output = True
            output_meter_right = 0.11

            def __init__(self, level):
                self.output_meter_left = level
                self.left, self.right = [], []
                self.add_output_meter_left_listener = self.left.append
                self.add_output_meter_right_listener = self.right.append
                self.output_meter_left_has_listener = self.left.__contains__
                self.output_meter_right_has_listener = self.right.__contains__
                self.remove_output_meter_left_listener = self.left.remove
                self.remove_output_meter_right_listener = self.right.remove

        class Harness:
            _sync_visible_meter_listeners = extracted_method("_sync_visible_meter_listeners")
            _create_level_change_handler = extracted_method("_create_level_change_handler")
            _on_output_level_changed = extracted_method("_on_output_level_changed")
            _track_has_output_meter = extracted_method("_track_has_output_meter")
            _remove_output_meter_listener_pair = extracted_method("_remove_output_meter_listener_pair")
            _mixer_meter_targets = {}
            _last_meter_values = {}
            _last_meter_activity_times = {}
            _track_level_listeners = {}
            _return_level_listeners = {}
            _master_level_listeners = {}
            mixer_status = True
            master_track = Track(0.99)
            return_tracks = []
            sent = []

            def song(self):
                return self

            def _send_midi(self, packet):
                self.sent.append(packet)

        harness = Harness()
        a, b = Track(0.25), Track(0.5)
        sync = harness._sync_visible_meter_listeners
        sync({0: a, 1: b, 127: harness.master_track})
        old_left, master = a.left[0], harness.master_track.left[0]
        harness.sent.clear()
        sync({0: a, 1: b, 127: harness.master_track})
        self.assertIs(a.left[0], old_left)
        self.assertEqual(harness.sent, [])
        sync({0: b, 1: a, 127: harness.master_track})
        self.assertEqual(harness.sent, [(0xB9, 0, 50), (0xBA, 0, 11), (0xB9, 1, 25), (0xBA, 1, 11)])
        self.assertIs(harness.master_track.left[0], master)
        self.assertEqual((len(a.left), len(a.right)), (1, 1))
        harness.sent.clear()
        b.output_meter_left = 0.85
        old_left()
        self.assertEqual(harness.sent, [])
        b.left[0]()
        self.assertEqual(harness.sent, [(0xB9, 0, 85)])
        a.has_audio_output = False
        sync({0: b, 1: a})
        self.assertEqual(harness.sent[-2:], [(0xB9, 1, 0), (0xBA, 1, 0)])
        self.assertEqual(set(harness._last_meter_activity_times), {(0, "left"), (0, "right")})
        self.assertEqual(harness.master_track.left, [])

    def test_text_sysex_escapes_every_reserved_symbol_once_and_preserves_frame_boundaries(self):
        class Harness:
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 8
            _escape_sysex_string = extracted_method("_escape_sysex_string")
            _send_sys_ex_message = extracted_method("_send_sys_ex_message")
            _sanitize_sysex_text = staticmethod(str)
            packets = []

            def _send_tap_midi(self, packet):
                self.packets.append(packet)

        constants = [node for node in tap_class_node().body if isinstance(node, ast.Assign)
                     and node.targets[0].id in ("SYSEX_STRING_ESCAPE_TABLE", "SYSEX_STRING_ESCAPE_PAIRS", "SYSEX_STRING_RESERVED_SYMBOLS")]
        namespace = {}
        exec(compile(ast.Module(body=constants, type_ignores=[]), str(SOURCE), "exec"), namespace)
        Harness.SYSEX_STRING_ESCAPE_TABLE = namespace["SYSEX_STRING_ESCAPE_TABLE"]
        Harness.SYSEX_STRING_ESCAPE_PAIRS = namespace["SYSEX_STRING_ESCAPE_PAIRS"]
        harness = Harness()
        symbols = "".join(namespace["SYSEX_STRING_RESERVED_SYMBOLS"])
        for repeat in (1, 2, 64):
            escaped = "".join(chr(92) + s for s in symbols)
            self.assertEqual(harness._escape_sysex_string("abc" + symbols * repeat), "abc" + escaped * repeat)
        for size in (0, 1, 7, 8, 9, 16, 17):
            harness.packets.clear()
            data = b"x" * size
            harness._send_sys_ex_message(data.decode(), 0x02)
            expected = [(0xF0, 0x02, 1, *data, 0xF7)] if size <= 8 else [
                (0xF0, 0x02, 1, 95 if i + 8 >= size else 36, *data[i:i + 8], 0xF7)
                for i in range(0, size, 8)
            ]
            self.assertEqual(harness.packets, expected)

    def test_live_dial_packets_are_lossless_and_delimiters_are_literal(self):
        class Harness:
            SYSEX_REMOTE_TO_APP = PROTOCOL_REGISTRY["TAP_SYSEX_REMOTE_TO_APP"]
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 240
            _send_live_dial_value = extracted_method("_send_live_dial_value")
            _send_chunked_binary_sys_ex_message = extracted_method("_send_chunked_binary_sys_ex_message")
            _sanitize_sysex_text = staticmethod(str)
            packets = []

            def _send_tap_midi(self, message):
                self.packets.append(message)

        harness = Harness()
        label = "-6.25 dB | 50% (A)" + chr(92)
        for dial in range(8):
            for value in [0, 1, 0.5, 64 / 127, 0.123456789, 1 / 3, 1e-12, 0.999999999, 32768 / 65535, 0.50000763]:
                harness._send_live_dial_value(dial, value, label)
                data = harness.packets.pop()
                self.assertEqual(data[:3], (240, 40, 1))
                self.assertEqual(data[-1], 247)
                self.assertTrue(bytes(data[2:-1]).isascii())
                self.assertEqual(data[3] & 7, dial)
                tag = data[3] >> 3
                if tag in (5, 7):
                    decoded, length = int(tag == 7), 0
                elif tag in (8, 9):
                    decoded, length = data[4] / (100 if tag == 8 else 127), 1
                elif tag == 6:
                    raw = (data[4] << 14) | (data[5] << 7) | data[6]
                    decoded, length = raw / 65535, 3
                elif 12 <= tag <= 15:
                    raw = ((tag & 3) << 14) | (data[4] << 7) | data[5]
                    decoded, length = round(raw / 65535, 9), 2
                elif tag == 10:
                    bits = sum(byte << (7 * i) for i, byte in enumerate(reversed(data[4:13])))
                    decoded, length = struct.unpack(">d", struct.pack(">Q", bits))[0], 9
                else:
                    self.assertLess(tag, 4)
                    units = tag
                    for byte in data[4:8]:
                        units = (units << 7) | byte
                    decoded, length = units / 1_000_000_000, 4
                self.assertEqual(decoded, value)
                self.assertEqual(bytes(data[4 + length:-1]).decode(), label)
        for raw in range(1, 65535):
            value = raw / 65535
            harness._send_live_dial_value(7, value, "")
            exact = harness.packets.pop()[3:-1]
            if raw % 13107 == 0:  # 1/5, 2/5, 3/5, 4/5 have shorter exact hundredths.
                self.assertEqual(exact, (71, round(value * 100)))
            else:
                self.assertEqual(exact, (55, raw >> 14, (raw >> 7) & 127, raw & 127))
            rounded = round(value, 9)
            harness._send_live_dial_value(7, rounded, "")
            packed = harness.packets.pop()[3:-1]
            if rounded == value:
                self.assertEqual(packed, exact)
            elif packed[0] >> 3 == 8:
                self.assertEqual(packed[1] / 100, rounded)
            else:
                self.assertEqual(packed, (103 | ((raw >> 14) << 3), (raw >> 7) & 127, raw & 127))
        for dial, value in [(-1, 0.5), (8, 1), (0, -1), (3, float("nan")), (4, 2)]:
            harness._send_live_dial_value(dial, value, label)
        self.assertEqual(harness.packets, [])
        harness._send_live_dial_value(7, 0.5, "x" * 239)
        self.assertEqual([message[3] for message in harness.packets], [36, 95])
        self.assertEqual(bytes(harness.packets[0][4:-1] + harness.packets[1][4:-1]), bytes([71, 50]) + b"x" * 239)

    def test_compact_metadata_preserves_escaped_boundaries_and_empty_slots(self):
        class Harness:
            _send_sys_ex_message = extracted_method("_send_sys_ex_message")
            _split_escaped_sysex_fields = extracted_method("_split_escaped_sysex_fields")
            _escape_parameter_field = extracted_method("_escape_parameter_field")
            _sanitize_sysex_text = staticmethod(str)
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 240
            packets = []

            def _send_tap_midi(self, data):
                self.packets.append(data)

        constants = [node for node in tap_class_node().body if isinstance(node, ast.Assign)
                     and node.targets[0].id in ("SYSEX_STRING_ESCAPE_CHAR", "SYSEX_STRING_ESCAPE_PAIRS",
                         "SYSEX_STRING_RESERVED_SYMBOLS", "PARAMETER_FIELD_ESCAPE_TABLE", "UNMAPPED_PARAMETER_METADATA_ITEM")]
        namespace = {}
        exec(compile(ast.Module(body=constants, type_ignores=[]), str(SOURCE), "exec"), namespace)
        for key in ("SYSEX_STRING_ESCAPE_CHAR", "PARAMETER_FIELD_ESCAPE_TABLE", "UNMAPPED_PARAMETER_METADATA_ITEM"):
            setattr(Harness, key, namespace[key])
        harness = Harness()
        plain = "-3.4 dB (A) 50% / 1:2 _ $"
        self.assertEqual(harness._escape_parameter_field(plain), plain)
        sep = chr(92)
        field = harness._escape_parameter_field("Left,Right|A;B" + sep)
        self.assertEqual(field, "Left" + sep + ",Right" + sep + "|A" + sep + ";B" + sep * 2)
        rows = [harness.UNMAPPED_PARAMETER_METADATA_ITEM] * 8
        harness._send_sys_ex_message(",".join(rows), 0x7D)
        self.assertEqual(harness.packets.pop(), (240, 125, 1, *b",,,,,,,", 247))
        rows[2] = field + "|0|1|0|0|0|"
        harness._send_sys_ex_message(",".join(rows), 0x7D)
        self.assertEqual(bytes(harness.packets.pop()[3:-1]).decode(), ",," + rows[2] + ",,,,,")

    def test_inactive_meter_expiry_repairs_a_missed_zero_without_clearing_a_tail(self):
        class Harness:
            MIXER_METER_INACTIVITY_TIMEOUT = 0.75
            _expire_inactive_mixer_meters = extracted_method("_expire_inactive_mixer_meters")

            def __init__(self):
                self.mixer_status = True
                self._last_meter_values = {
                    (2, "left"): 73,
                    (2, "right"): 68,
                    (3, "left"): 73,
                    (3, "right"): 68,
                }
                self._last_meter_activity_times = {
                    (2, "left"): 1.0,
                    (2, "right"): 1.0,
                    (3, "left"): 1.5,
                    (3, "right"): 1.5,
                }
                self.sent = []

            def _song_is_playing(self):
                return False

            def _send_midi(self, message):
                self.sent.append(message)

        harness = Harness()
        harness._expire_inactive_mixer_meters(now=2.0)

        self.assertEqual(harness.sent, [
            (0xB0 | 9, 2, 0),
            (0xB0 | 10, 2, 0),
        ])
        self.assertEqual(harness._last_meter_values[(3, "left")], 73)
        self.assertEqual(harness._last_meter_values[(3, "right")], 68)

        harness._expire_inactive_mixer_meters(now=2.0)
        self.assertEqual(len(harness.sent), 2)

    def test_repeated_identical_low_meter_callback_extends_tail_activity(self):
        class Track:
            has_audio_output = True
            output_meter_left = 0.01

        class Harness:
            _on_output_level_changed = extracted_method("_on_output_level_changed")

            def __init__(self):
                self.mixer_status = True
                self._mixer_meter_targets = {2: Track()}
                self._last_meter_values = {(2, "left"): 1}
                self._last_meter_activity_times = {(2, "left"): 12.0}
                self.sent = []

            def _track_has_output_meter(self, track):
                return bool(track and track.has_audio_output)

            def _send_midi(self, message):
                self.sent.append(message)

        harness = Harness()
        harness._on_output_level_changed(2, "left")
        self.assertGreater(harness._last_meter_activity_times[(2, "left")], 12.0)
        self.assertEqual(harness.sent, [])

    def test_song_stop_does_not_clear_meters_while_tails_can_still_arrive(self):
        class Harness:
            _on_song_is_playing_changed = extracted_method("_on_song_is_playing_changed")

            def __init__(self):
                self.events = []

            def _send_transport_state(self):
                self.events.append("transport")

            def _song_is_playing(self):
                return False

            def _flush_playing_note_feedback(self):
                self.events.append("notes")

            def _sync_follow_actions_to_transport(self):
                self.events.append("follow-actions")

        harness = Harness()
        harness._on_song_is_playing_changed()

        self.assertEqual(
            harness.events,
            ["transport", "notes", "follow-actions"],
        )

    def test_every_registered_app_route_is_present_in_semantic_dispatch(self):
        full_handler = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_handle_full_sysex"
        )
        dispatched_routes = {
            comparison.comparators[0].value
            for comparison in ast.walk(full_handler)
            if isinstance(comparison, ast.Compare)
            and len(comparison.ops) == 1
            and isinstance(comparison.ops[0], ast.Eq)
            and isinstance(comparison.left, ast.Name)
            and comparison.left.id == "route"
            and isinstance(comparison.comparators[0], ast.Constant)
            and isinstance(comparison.comparators[0].value, str)
        }
        registered_routes = {
            spec.route
            for spec in PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE_SPECS"]
        }
        self.assertEqual(dispatched_routes, registered_routes)

    def test_literal_remote_sysex_senders_are_covered_by_remote_registry(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        literal_sender_ids = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {
                    "_send_sys_ex_message",
                    "_send_binary_sys_ex_message",
                    "_send_chunked_binary_sys_ex_message",
                }
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, int)
            ):
                literal_sender_ids.add(node.args[1].value)
            if (
                isinstance(node, (ast.Tuple, ast.List))
                and len(node.elts) >= 2
                and isinstance(node.elts[0], ast.Constant)
                and node.elts[0].value == 0xF0
                and isinstance(node.elts[1], ast.Constant)
                and isinstance(node.elts[1].value, int)
            ):
                literal_sender_ids.add(node.elts[1].value)

        remote_registry = PROTOCOL_REGISTRY["TAP_SYSEX_REMOTE_TO_APP"]
        self.assertTrue(literal_sender_ids)
        self.assertEqual(literal_sender_ids - set(remote_registry), set())

    def test_handle_sysex_passes_registry_route_and_rejects_reserved_ids(self):
        class Harness(SysExHarness):
            def __init__(self):
                super().__init__()
                self.routes = []

            def _handle_full_sysex(self, message, message_spec=None):
                self.received.append(message)
                self.routes.append(message_spec.route)

        harness = Harness()
        harness.handle_sysex([0xF0, 0x09, 0x01, 0xF7])
        harness.handle_sysex([0xF0, 0x59, ord("$"), 0x01, 0xF7])
        harness.handle_sysex([0xF0, 0x7F, 0x01, 0xF7])

        self.assertEqual(harness.received, [[0xF0, 0x09, 0x01, 0xF7]])
        self.assertEqual(harness.routes, ["fireClip"])
        self.assertNotIn(0x59, harness._sysex_buffers)

    def test_performance_diagnostics_disabled_path_is_quiet_and_empty(self):
        class FailingClock:
            def __call__(self):
                raise AssertionError("disabled diagnostics must not read the clock")

        emitted = []
        diagnostics = TapPerformanceDiagnostics(
            enabled=False,
            clock=FailingClock(),
            emit=emitted.append,
        )

        diagnostics.record_incoming_sysex(49, 12)
        diagnostics.record_outgoing_sysex((0xF0, 49, 0x01, 0xF7))
        diagnostics.record_selected_clip_notes_call()
        diagnostics.record_selected_clip_metadata_call()
        diagnostics.record_listener_binding("song", 1)

        self.assertEqual(diagnostics.snapshot(), {"enabled": False})
        self.assertIsNone(diagnostics.emit_summary("test"))
        diagnostics.maybe_emit_summary()
        self.assertEqual(emitted, [])

    def test_performance_diagnostics_aggregates_and_emits_one_compact_summary(self):
        now = [10.0]
        emitted = []

        def clock():
            return now[0]

        diagnostics = TapPerformanceDiagnostics(
            enabled=True,
            clock=clock,
            emit=emitted.append,
        )
        started_at = diagnostics.start_operation()
        now[0] = 10.25
        self.assertAlmostEqual(
            diagnostics.finish_operation("periodic", started_at),
            0.25,
        )
        diagnostics.record_traversal("tracks", 3)
        diagnostics.record_incoming_sysex(49, 10)
        diagnostics.record_outgoing_sysex((0xF0, 49, 0x01, 1, 0xF7))
        diagnostics.record_selected_clip_notes_call()
        diagnostics.record_selected_clip_notes_fetch(0.125, 24)
        diagnostics.record_selected_clip_notes_payload(120, 2)
        diagnostics.record_selected_clip_notes_suppression()
        diagnostics.record_selected_clip_metadata_call()
        diagnostics.record_selected_clip_metadata_payload(80, 1)
        diagnostics.record_selected_clip_metadata_coalesced()
        diagnostics.record_listener_binding("song", 2)

        snapshot = diagnostics.snapshot()
        self.assertEqual(snapshot["operations"]["periodic"], (1, 0.25, 0.25))
        self.assertEqual(snapshot["traversals"], {"tracks": 3})
        self.assertEqual(snapshot["incoming_sysex_packets"], {"49": 1})
        self.assertEqual(snapshot["incoming_sysex_bytes"], {"49": 10})
        self.assertEqual(snapshot["outgoing_sysex_bytes"], {"49": 5})
        self.assertEqual(snapshot["selected_clip_notes_fetched"], 24)
        self.assertEqual(snapshot["selected_clip_notes_payload_bytes"], 120)
        self.assertEqual(snapshot["selected_clip_notes_chunks"], 2)
        self.assertEqual(snapshot["selected_clip_notes_suppressions"], 1)
        self.assertEqual(snapshot["selected_clip_metadata_payload_bytes"], 80)
        self.assertEqual(snapshot["selected_clip_metadata_coalesced"], 1)
        self.assertEqual(snapshot["listener_totals"], {"song": 2})

        summary = diagnostics.emit_summary("baseline")
        self.assertEqual(emitted, [summary])
        self.assertTrue(summary.startswith("TapPerf reason=baseline "))
        self.assertIn("inBytes=49=10", summary)
        self.assertNotIn("event=", summary)

    def test_outgoing_diagnostics_fast_path_does_not_inspect_the_message(self):
        class Harness:
            _send_tap_midi = extracted_method("_send_tap_midi")

            def __init__(self):
                self.sent = []

            def _send_midi(self, message):
                self.sent.append(message)

            @property
            def _performance_diagnostics(self):
                raise AssertionError("disabled path must not inspect diagnostics")

        harness = Harness()
        message = object()
        harness._send_tap_midi(message)
        self.assertEqual(harness.sent, [message])

    def test_incoming_diagnostics_count_only_framed_dispatches(self):
        class Harness:
            SYSEX_APP_TO_REMOTE = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
            SYSEX_CHUNK_INACTIVITY_TIMEOUT = 2.0
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 4096
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID = {}
            CHUNKED_INCOMING_SYSEX_IDS = ()
            handle_sysex = extracted_method("handle_sysex")

            def __init__(self):
                self._sysex_buffers = {}
                self._performance_diagnostics = TapPerformanceDiagnostics(enabled=True)
                self.dispatched = []

            def _handle_full_sysex(self, message, _message_spec=None):
                self.dispatched.append(message)

        harness = Harness()
        globals_map = Harness.handle_sysex.__globals__
        previous = globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"]
        globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"] = True
        try:
            harness.handle_sysex([0xF0, 9, 0xF7])
            harness.handle_sysex([0xF0, 9, 1, 0xF7])
        finally:
            globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"] = previous

        self.assertEqual(harness.dispatched, [[0xF0, 9, 1, 0xF7]])
        self.assertEqual(
            harness._performance_diagnostics.snapshot()["incoming_sysex_packets"],
            {"9": 1},
        )

    def test_direct_sysex_fast_path_does_not_read_clock_without_partial_chunks(self):
        class FailingClock:
            @staticmethod
            def monotonic():
                raise AssertionError("direct SysEx should not read the chunk clock")

        harness = SysExHarness()
        globals_map = SysExHarness.handle_sysex.__globals__
        previous_time = globals_map["time"]
        globals_map["time"] = FailingClock
        try:
            harness.handle_sysex([0xF0, 9, 1, 0xF7])
        finally:
            globals_map["time"] = previous_time

        self.assertEqual(harness.received, [[0xF0, 9, 1, 0xF7]])

    def test_incoming_diagnostics_count_accepted_physical_chunks_not_reconstruction(self):
        class Harness:
            SYSEX_APP_TO_REMOTE = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
            SYSEX_CHUNK_INACTIVITY_TIMEOUT = 2.0
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 4096
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID = {}
            CHUNKED_INCOMING_SYSEX_IDS = (60,)
            handle_sysex = extracted_method("handle_sysex")

            def __init__(self):
                self._sysex_buffers = {}
                self._performance_diagnostics = TapPerformanceDiagnostics(enabled=True)
                self.dispatched = []

            def _handle_full_sysex(self, message, _message_spec=None):
                self.dispatched.append(message)

        harness = Harness()
        globals_map = Harness.handle_sysex.__globals__
        previous = globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"]
        globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"] = True
        try:
            harness.handle_sysex([0xF0, 60, ord("$"), 1, 0xF7])
            harness.handle_sysex([0xF0, 60, ord("_"), 2, 0xF7])
        finally:
            globals_map["PERFORMANCE_DIAGNOSTICS_ENABLED"] = previous

        snapshot = harness._performance_diagnostics.snapshot()
        self.assertEqual(harness.dispatched, [[0xF0, 60, 1, 2, 0xF7]])
        self.assertEqual(snapshot["incoming_sysex_packets"], {"60": 2})
        self.assertEqual(snapshot["incoming_sysex_bytes"], {"60": 10})

    def test_playing_note_feedback_flushes_each_active_pitch_once(self):
        harness = PlayingNoteFeedbackHarness()
        harness.currently_playing_notes[36] = True
        harness.currently_playing_notes[42] = True

        harness._flush_playing_note_feedback()
        harness._flush_playing_note_feedback()

        self.assertEqual(harness.note_offs, [(36, 0, 0), (42, 0, 0)])
        self.assertFalse(any(harness.currently_playing_notes))
        self.assertEqual(harness.current_clip_notes, [])
        self.assertEqual(harness.last_playing_position, 0.0)

    def test_playing_note_feedback_scans_once_and_keeps_event_order(self):
        harness = PlayingNoteFeedbackHarness()
        self.assertEqual(
            harness._playing_note_feedback_changes([(36, 1.0, 1.5), (36, 1.1, 1.5)], 1.1),
            ([], [36, 36]),
        )
        for pitch in (36, 42, 64, 90):
            harness.currently_playing_notes[pitch] = True
        harness.last_playing_position = 1.0

        # A single-use iterator catches repeated scans. The attack interval
        # includes both edges, and each pitch may have multiple note starts.
        stopped, started = harness._playing_note_feedback_changes(iter([
            (90, 0.0, 1.5),
            (36, 0.5, 1.1),
            (42, 2.0, 4.0),
            (64, 1.0, 1.25),
            (36, 1.05, 2.0),
            (64, 1.1, 2.0),
        ]), 1.1)
        self.assertEqual(stopped, [36, 42])
        self.assertEqual(started, [64, 36, 64])

    def test_note_ids_use_five_little_endian_seven_bit_bytes(self):
        encode = extracted_method("_to_5_7bit_bytes")
        for value in (0, 127, 128, 16384, 0x1FFFFFFF, (1 << 35) - 1):
            expected = [(value >> shift) & 0x7F for shift in range(0, 35, 7)]
            self.assertEqual(encode(self, value), expected)

    def test_idle_clip_status_flushes_stale_playing_note_feedback(self):
        stopped_slot = type("Slot", (), {"has_clip": True, "is_playing": False})()
        harness = PlayingNoteFeedbackHarness((stopped_slot,))
        harness.currently_playing_notes[38] = True

        harness._check_clip_playing_status()

        self.assertEqual(harness.note_offs, [(38, 0, 0)])
        self.assertEqual(harness.seq_clip_playing_status, 2)
        self.assertEqual(harness.cc_messages, [(70, 11, 2)])

    def test_playing_clip_status_keeps_active_note_feedback(self):
        playing_slot = type("Slot", (), {"has_clip": True, "is_playing": True})()
        harness = PlayingNoteFeedbackHarness((playing_slot,))
        harness.currently_playing_notes[38] = True

        harness._check_clip_playing_status()

        self.assertEqual(harness.note_offs, [])
        self.assertTrue(harness.currently_playing_notes[38])
        self.assertEqual(harness.seq_clip_playing_status, 0)

    def test_eq8_visualization_payload_has_fixed_compact_band_order_and_scale(self):
        payload = EQ8VisualizationHarness()._eq8_visualization_payload()
        self.assertEqual(len(payload), 43)
        self.assertEqual(payload[:3], (1, 1, 95))
        self.assertEqual(payload[3:8], (1, 0, 13, 64, 32))
        self.assertEqual(payload[23], 0)  # Band 5 disabled flag.
        self.assertEqual(payload[-5:], (1, 127, 102, 64, 32))

    def test_eq8_overview_drag_edits_frequency_and_gain_in_one_undo(self):
        harness = EQ8VisualizationHarness()
        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 2, 0, 64, 96, 0, 0xF7]
        )
        frequency = next(
            parameter for parameter in harness.parameters
            if parameter.name == "2 Frequency B"
        )
        gain = next(
            parameter for parameter in harness.parameters
            if parameter.name == "2 Gain B"
        )
        self.assertAlmostEqual(frequency.value, 64.0 / 127.0)
        self.assertAlmostEqual(gain.value, 96.0 / 127.0)
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 0))

        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 2, 0, 80, 100, 2, 0xF7]
        )
        self.assertAlmostEqual(frequency.value, 80.0 / 127.0)
        self.assertAlmostEqual(gain.value, 100.0 / 127.0)
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 1))

    def test_eq8_overview_multitouch_waits_for_last_band_before_closing_undo(self):
        harness = EQ8VisualizationHarness()
        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 2, 0, 64, 96, 0, 0xF7]
        )
        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 3, 0, 72, 88, 0, 0xF7]
        )
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 0))

        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 2, 0, 80, 100, 2, 0xF7]
        )
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 0))

        harness._handle_eq8_visualization_edit(
            [0xF0, 0x65, 1, 1, 3, 0, 76, 92, 2, 0xF7]
        )
        self.assertEqual((harness.undo_begins, harness.undo_ends), (1, 1))

    def test_v55_generated_writer_batches_four_events_per_live_callback(self):
        assignment = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "AUTOMATION_EXACT_EVENT_BATCH_SIZE"
                for target in node.targets
            )
        )
        self.assertEqual(ast.literal_eval(assignment.value), 4)

    def test_v55_remote_generator_matches_swift_count_and_checksum_fixtures(self):
        harness = GeneratedShapeHarness()
        fixtures = (
            # shape, period, phase fraction, count, canonical checksum
            (0, 0.125, 0.17, 142, 0x07189B5F),
            (3, 0.5, 0.83, 38, 0x765D8021),
            (1, 0.5, 0.55, 137, 0x50DEC20B),
            (1, 0.5, 1.0, 189, 0x6B2C6522),
            (6, 1.3333333333333333, 0.5, 8, 0x13AE2848),
            (10, 0.25, 0.99, 20, 0x330C1DA6),
            (11, 0.25, 0.01, 36, 0x0EE938FF),
        )
        for shape, period, phase, expected_count, expected_checksum in fixtures:
            nodes = harness._generated_automation_nodes(
                shape, 0.0, 4.375, period, phase,
                0.07, 0.11, 23, False
            )
            canonical = ",".join(
                harness._generated_automation_compact_entry(node)
                for node in nodes
            )
            self.assertEqual(len(nodes), expected_count, shape)
            self.assertEqual(
                harness._automation_payload_checksum(canonical),
                expected_checksum,
                shape
            )

    def test_generated_shape_uses_the_response_rounded_domain_after_extension(self):
        harness = GeneratedShapeHarness()
        # This is the exact range/padding pair captured after a duplication.
        # Live retained 6.333334895 while the app correctly received the
        # protocol's six-decimal 6.333335 domain. Both generators must use the
        # latter or the clipped sine coefficient hashes differently.
        domain = harness._automation_wire_domain((0.0, 6.333334895))
        nodes = harness._generated_automation_nodes(
            0, domain[0], domain[1], 1.0, 0.0,
            0.24, 0.29, 0, False
        )
        canonical = ",".join(
            harness._generated_automation_compact_entry(node)
            for node in nodes
        )

        self.assertEqual(domain, (0.0, 6.333335))
        self.assertEqual(len(nodes), 27)
        self.assertEqual(
            harness._automation_payload_checksum(canonical),
            0x42E5810D
        )

    def test_v55_terminal_group_is_always_linear(self):
        harness = GeneratedShapeHarness()
        for shape in range(12):
            nodes = harness._generated_automation_nodes(
                shape, 0.0, 4.375, 0.5, 0.37,
                0.0, 0.0, 19, False
            )
            terminal = max(node[0] for node in nodes)
            terminal_nodes = [
                node for node in nodes if abs(node[0] - terminal) <= 0.000001
            ]
            self.assertTrue(terminal_nodes, shape)
            self.assertTrue(all(
                tuple(node[2:6]) == (0.5, 0.5, 0.5, 0.5)
                for node in terminal_nodes
            ), shape)

    def test_v55_binary_command_rebuilds_and_dispatches_one_complete_shape(self):
        class Harness(GeneratedShapeHarness):
            _handle_generated_automation_shape = extracted_method(
                "_handle_generated_automation_shape"
            )

            def __init__(self):
                self.received_fields = None
                self.received_compact_response = None
                self.errors = []
                self.traces = []
                self._automation_exact_stream = None

            def _automation_trace(self, transaction, stage, details=""):
                self.traces.append((str(transaction), stage, details))

            def _resolve_automation_context(self, token, revision):
                self.assertions = (token, revision)
                return ({
                    "control_index": 6,
                    "clip": object(),
                    "device_param": object(),
                    "domain": (0.0, 4.375),
                    "point_duration": 1.0 / 16.0,
                }, None, (), revision, "ok")

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _handle_exact_automation_full_write(
                    self, fields, compact_response=False):
                self.received_fields = fields
                self.received_compact_response = compact_response

            def _finalize_automation_pencil_stroke(self):
                pass

            def _fail_exact_automation_full_write(self, _state):
                raise AssertionError("no previous write should exist")

            def _automation_write_error_response(self, *arguments, **keywords):
                self.errors.append((arguments, keywords))

        def encode_3(value):
            return [(value >> 14) & 0x7f, (value >> 7) & 0x7f, value & 0x7f]

        def encode_le(value, width):
            return [(int(value) >> (offset * 7)) & 0x7f for offset in range(width)]

        def encode_double(value):
            bits = struct.unpack(">Q", struct.pack(">d", value))[0]
            return encode_le(bits, 10)

        harness = Harness()
        payload = (
            [0x47, 1, 0]
            + encode_3(91)
            + [6, 0]
            + encode_le(0x2A, 5)
            + encode_le(0xABCDEF0123456789, 10)
            + encode_double(0.125)
            + encode_double(0.17)
            + encode_double(0.07)
            + encode_double(0.11)
            + encode_3(23)
            + encode_3(142)
            + encode_le(0x07189B5F, 5)
        )
        payload += encode_le(
            harness._generated_automation_wire_checksum(payload), 5
        )
        harness._handle_generated_automation_shape(tuple(payload))

        self.assertEqual(len(payload), 79)
        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.assertions, ("0000002A", "ABCDEF0123456789"))
        self.assertIsNotNone(harness.received_fields)
        self.assertEqual(harness.received_fields[0], "F")
        self.assertEqual(harness.received_fields[1], "6")
        self.assertEqual(harness.received_fields[8], "142")
        self.assertEqual(harness.received_fields[10], "91")
        self.assertTrue(harness.received_compact_response)
        self.assertTrue(any(
            transaction == "91"
            and stage == "compact_shape_valid"
            and "writer=direct_rtl" in details
            for transaction, stage, details in harness.traces
        ))

        # Dropping Ball owns this field as Bounce, where the upper endpoint is
        # a real value. Periodic shapes still reserve 1.0 as wrapped phase 0.
        ball_payload = (
            [0x47, 1, 0]
            + encode_3(92)
            + [6, 1]
            + encode_le(0x2A, 5)
            + encode_le(0xABCDEF0123456789, 10)
            + encode_double(0.5)
            + encode_double(1.0)
            + encode_double(0.07)
            + encode_double(0.11)
            + encode_3(23)
            + encode_3(189)
            + encode_le(0x6B2C6522, 5)
        )
        ball_payload += encode_le(
            harness._generated_automation_wire_checksum(ball_payload), 5
        )
        harness._handle_generated_automation_shape(tuple(ball_payload))

        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.received_fields[8], "189")
        self.assertEqual(harness.received_fields[10], "92")

    def test_flin_rate_curves_never_duplicate_and_ignore_note_quantization(self):
        harness = FlinTimingHarness()
        clip = type("Clip", (), {"signature_numerator": 4, "signature_denominator": 4})()

        for base_quarters in (1, 2, 4, 8, 12, 16, 32, 64):
            for mode in range(4):
                baseline = None
                for quantization in range(6):
                    periods = harness._flin_period_ticks_for_rows({
                        "base_quarters": base_quarters,
                        "rate_mode": mode,
                        "quantization": quantization,
                    }, clip)
                    self.assertEqual(len(set(periods)), 16)
                    self.assertTrue(all(left < right for left, right in zip(periods, periods[1:])))
                    if baseline is None:
                        baseline = periods
                    self.assertEqual(periods, baseline)

        self.assertEqual(
            harness._flin_period_ticks_for_rows({"base_quarters": 16, "rate_mode": 0}, clip),
            tuple(range(16, 257, 16)),
        )

    def test_flin_note_quantization_snaps_only_onsets_and_wraps_loop_end(self):
        harness = FlinTimingHarness()
        self.assertEqual(harness._flin_quantized_note_start({"quantization": 0}, 0.1875, 4.0), 0.1875)
        self.assertEqual(harness._flin_quantized_note_start({"quantization": 2}, 0.1875, 4.0), 0.25)
        self.assertEqual(harness._flin_quantized_note_start({"quantization": 4}, 3.75, 4.0), 0.0)

    def test_flin_quantization_defaults_to_first_placement_only(self):
        harness = FlinTimingHarness()
        first_only = harness._flin_note_starts(
            {"quantization": 2}, phase_ticks=1, period_ticks=3, loop_ticks=16
        )
        quantize_all = harness._flin_note_starts(
            {"quantization": 2, "quantize_all": True},
            phase_ticks=1,
            period_ticks=3,
            loop_ticks=16,
        )

        self.assertEqual(first_only, (0.0, 0.1875, 0.375, 0.5625, 0.75, 0.9375))
        self.assertEqual(quantize_all, (0.0, 0.25, 0.5, 0.75))

    def test_flin_v2_protocol_requires_quantize_all_and_rejects_legacy_shapes(self):
        harness = FlinProtocolHarness()
        marker = harness._flin_marker({
            "kind": 0,
            "quantization": 2,
            "quantize_all": True,
            "base_quarters": 8,
            "rate_mode": 1,
            "horizon_bars": 32,
            "mapping_mode": 0,
            "global_offset": 0,
            "view_page": 0,
            "base_pitch": 60,
            "seed": 7,
            "default_velocity": 100,
            "limited": False,
            "columns": [],
        })
        parsed = harness._flin_info_from_name(marker)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["quantize_all"])
        self.assertIsNone(harness._flin_info_from_name(marker.replace("|a=1|", "|a=2|")))
        self.assertIsNone(harness._flin_info_from_name(marker.replace("TapFlin:v2", "TapFlin:v1")))

        columns = ",".join(
            "{}:0:0:1:0:{}:0:{}:100:100:0".format(index, index, index)
            for index in range(16)
        )
        payload = [
            "v2", "settings", "0", "2", "0", "8", "1", "32", "0",
            "0", "0", "60", "7", "100", columns,
        ]
        self.assertFalse(harness._flin_settings_from_payload(payload)["quantize_all"])
        malformed_boolean = list(payload)
        malformed_boolean[4] = "2"
        self.assertIsNone(harness._flin_settings_from_payload(malformed_boolean))
        self.assertIsNone(harness._flin_settings_from_payload(payload[:-1]))

    def test_identical_selected_clip_snapshot_is_only_suppressed_briefly(self):
        harness = SelectedClipSnapshotHarness()

        harness.send_selected_clip_notes()
        harness.send_selected_clip_notes()
        self.assertEqual(len(harness.sent), 1)

        harness._last_selected_clip_notes_sent_at -= 1.0
        harness.send_selected_clip_notes()
        self.assertEqual(len(harness.sent), 2)

    def test_selected_clip_invalidations_fetch_each_family_once_per_tick(self):
        harness = SelectedClipInvalidationHarness()

        harness._invalidate_selected_clip("metadata", "audio")
        harness._invalidate_selected_clip("metadata", "notes")

        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.sent, [])
        harness.scheduled[0][1]()
        self.assertEqual(harness.sent, ["audio", "metadata", "notes"])

    def test_selected_clip_batch_defers_and_flushes_the_authoritative_snapshot(self):
        harness = SelectedClipInvalidationHarness()
        harness._begin_selected_clip_update_batch()
        harness._invalidate_selected_clip("metadata", "audio")
        harness._invalidate_selected_clip("notes")
        self.assertEqual(harness.scheduled, [])

        harness._end_selected_clip_update_batch()
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled[0][1]()
        self.assertEqual(harness.sent, ["audio", "metadata", "notes"])

    def test_remote_state_invalidations_coalesce_simpler_and_group_updates(self):
        harness = RemoteStateInvalidationHarness()
        harness._queue_remote_state_flush()
        harness._mark_group_state_dirty()
        harness._mark_group_state_dirty()

        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled[0][1]()
        self.assertEqual(harness.sent, ["simpler", "groups"])

    def test_stale_remote_and_selected_clip_flushes_are_inert_after_lifecycle_reset(self):
        remote = RemoteStateInvalidationHarness()
        remote._queue_remote_state_flush()
        remote_callback = remote.scheduled[0][1]
        remote._invalidate_deferred_remote_refreshes()
        remote_callback()
        self.assertEqual(remote.sent, [])
        self.assertFalse(remote._remote_state_flush_scheduled)

        selected_clip = SelectedClipInvalidationHarness()
        selected_clip._invalidate_selected_clip("metadata", "audio", "notes")
        selected_callback = selected_clip.scheduled[0][1]
        selected_clip._invalidate_deferred_remote_refreshes()
        selected_callback()
        self.assertEqual(selected_clip.sent, [])
        self.assertFalse(selected_clip._selected_clip_flush_scheduled)

    def test_nested_rack_device_topology_invalidates_selected_simpler_cache(self):
        harness = NestedTopologyHarness()
        harness._sync_selected_track_device_topology_listener()

        self.assertIn("devices", harness.track.listeners)
        self.assertIn("chains", harness.rack.listeners)
        self.assertIn("devices", harness.chain.listeners)

        harness.chain.listeners["devices"]()
        self.assertEqual(harness.invalidated, 1)
        self.assertEqual(harness.queued, 1)

        harness._remove_selected_track_device_topology_listener()
        self.assertEqual(harness._selected_track_device_topology_bindings, [])
        self.assertEqual(harness.chain.listeners, {})

    def test_mapped_parameter_feedback_reuses_native_device_membership(self):
        comparisons = [0]

        class Parameter:
            def __eq__(self, other):
                comparisons[0] += 1
                return self is other

        class Device:
            def __init__(self):
                self.reads = 0
                self.values = tuple(Parameter() for _ in range(512))

            @property
            def parameters(self):
                self.reads += 1
                return self.values

        class Harness:
            _native_parameters_for_device = extracted_method(
                "_native_parameters_for_device"
            )
            _invalidate_native_parameter_cache = extracted_method(
                "_invalidate_native_parameter_cache"
            )
            _current_connected_parameter_for_control = extracted_method(
                "_current_connected_parameter_for_control"
            )

            def __init__(self, device):
                self.device = device
                self.mapped = device.values[-1]
                self._invalidate_native_parameter_cache()

            def _is_simpler_device(self, _device):
                return False

            def _track_device_is_selected(self):
                return False

            def _simpler_main_active(self):
                return False

            def _selected_device(self):
                return self.device

            def _mapped_parameter_for_device_control(self, _index):
                return self.mapped

            def _current_bank_parameter_for_control(self, *_args):
                return None

        device = Device()
        harness = Harness(device)
        for _ in range(100):
            self.assertIs(
                harness._current_connected_parameter_for_control(0),
                harness.mapped
            )
        self.assertEqual(device.reads, 1)
        self.assertEqual(comparisons[0], 0)

        device.values = tuple(Parameter() for _ in range(512))
        harness.mapped = device.values[-1]
        harness._invalidate_native_parameter_cache()
        self.assertIs(harness._current_connected_parameter_for_control(0), harness.mapped)
        self.assertEqual(device.reads, 2)

        next_device = Device()
        harness.device = next_device
        self.assertIsNone(harness._current_connected_parameter_for_control(0))
        self.assertEqual(next_device.reads, 1)
        harness.mapped = next_device.values[-1]
        self.assertIs(harness._current_connected_parameter_for_control(0), harness.mapped)
        self.assertEqual(next_device.reads, 1)

    def test_disconnect_and_set_replacement_invalidate_deferred_refreshes(self):
        source = SOURCE.read_text(encoding="utf-8")
        disconnect = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "disconnect"
        )
        replacement = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_check_for_new_song"
        )
        disconnect_calls = [
            child.func.attr for child in ast.walk(disconnect)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]
        replacement_calls = [
            child.func.attr for child in ast.walk(replacement)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]
        self.assertIn("_invalidate_deferred_remote_refreshes", disconnect_calls)
        self.assertIn("_remove_selected_track_device_topology_listener", disconnect_calls)
        self.assertIn("_remove_group_fold_state_listeners", disconnect_calls)
        self.assertIn("_remove_drum_pad_name_listeners", disconnect_calls)
        self.assertIn("_invalidate_deferred_remote_refreshes", replacement_calls)
        self.assertIn("_remove_drum_pad_name_listeners", replacement_calls)

    def test_scene_topology_refresh_coalesces_and_respects_lifecycle_generation(self):
        class Harness:
            _on_scenes_changed = extracted_method("_on_scenes_changed")

            def __init__(self):
                self._scene_topology_refresh_scheduled = False
                self._remote_refresh_generation = 3
                self.seq_status = True
                self.scheduled = []
                self.calls = []

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _register_clip_listeners(self):
                self.calls.append("listeners")

            def _update_clip_slots(self):
                self.calls.append("grid")

            def start_step_seq(self):
                self.calls.append("sequencer")

        harness = Harness()
        harness._on_scenes_changed()
        harness._on_scenes_changed()
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled[0][1]()
        self.assertEqual(harness.calls, ["listeners", "grid", "sequencer"])

        stale = Harness()
        stale._on_scenes_changed()
        stale._remote_refresh_generation += 1
        stale.scheduled[0][1]()
        self.assertEqual(stale.calls, [])

    def test_scene_and_sequencer_lifecycle_hooks_are_registered_and_rebound(self):
        source = SOURCE.read_text(encoding="utf-8")
        ensure = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_ensure_song_listeners"
        )
        remove = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_remove_song_listeners"
        )
        replacement = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_check_for_new_song"
        )
        snapshot = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_send_current_project_state"
        )
        ensure_source = ast.get_source_segment(source, ensure)
        remove_source = ast.get_source_segment(source, remove)
        replacement_source = ast.get_source_segment(source, replacement)
        snapshot_source = ast.get_source_segment(source, snapshot)
        self.assertIn('"scenes", self._on_scenes_changed', ensure_source)
        self.assertIn('("scenes", self._on_scenes_changed)', remove_source)
        self.assertIn("self.stop_step_seq()", replacement_source)
        self.assertIn("self.start_step_seq()", snapshot_source)
        self.assertNotIn("self._invalidate_selected_clip(", snapshot_source)

        start = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "start_step_seq"
        )
        start_calls = [
            child.func.attr for child in ast.walk(start)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]
        self.assertEqual(start_calls.count("send_selected_clip_metadata"), 1)
        self.assertEqual(start_calls.count("send_selected_clip_notes"), 1)
        self.assertEqual(start_calls.count("_flush_selected_clip_updates"), 1)

    def test_same_slot_clip_replacement_rebinds_listeners_and_sends_one_snapshot(self):
        class Clip:
            def __init__(self, midi):
                self.is_midi_clip = midi
                self.notes_listener = None

            def notes_has_listener(self, listener):
                return self.notes_listener == listener

            def add_notes_listener(self, listener):
                self.notes_listener = listener

            def remove_notes_listener(self, listener):
                if self.notes_listener == listener:
                    self.notes_listener = None

        class Slot:
            def __init__(self, clip):
                self.clip = clip
                self.has_listener = None

            @property
            def has_clip(self):
                return self.clip is not None

            def has_clip_has_listener(self, listener):
                return self.has_listener == listener

            def add_has_clip_listener(self, listener):
                self.has_listener = listener

            def remove_has_clip_listener(self, listener):
                if self.has_listener == listener:
                    self.has_listener = None

        class Harness:
            start_step_seq = extracted_method("start_step_seq")

            def __init__(self, slot, previous_clip):
                self._song = type("Song", (), {
                    "view": type("View", (), {"highlighted_clip_slot": slot})()
                })()
                self.last_selected_clip_slot = slot
                self._step_seq_listener_clip = previous_clip
                # Simulate a new clip whose serialized notes would produce the
                # same signature as the old one.  The rebind must clear this
                # before the initial selected-clip snapshot is generated.
                self._last_selected_clip_notes_signature = ("identical",)
                self._last_selected_clip_notes_sent_at = 1.0
                self.last_raw_notes = ("old",)
                self.sent = []
                self.metadata_removed = []
                self.metadata_added = []

            def song(self):
                return self._song

            def send_selected_clip_metadata(self):
                current_clip = self._song.view.highlighted_clip_slot.clip
                if self._step_seq_listener_clip is not current_clip:
                    raise AssertionError("metadata sent before the current clip was rebound")
                if current_clip is not None and self.metadata_added != [current_clip]:
                    raise AssertionError("metadata sent before current clip metadata listeners")
                self.sent.append("metadata")

            def send_selected_clip_notes(self):
                if self._last_selected_clip_notes_signature == ("identical",):
                    return
                if self._step_seq_listener_clip is not self._song.view.highlighted_clip_slot.clip:
                    raise AssertionError("notes sent before the current clip was rebound")
                self.sent.append("notes")

            def _flush_selected_clip_updates(self):
                self.sent.append("flush")

            def _check_clip_playing_status(self, force=False):
                pass

            def remove_clip_metadata_listeners(self, clip):
                self.metadata_removed.append(clip)

            def add_clip_metadata_listeners(self, clip):
                self.metadata_added.append(clip)

            def on_highlighted_slot_changed(self):
                pass

            def _debug_log(self, message):
                raise AssertionError(message)

        old_clip = Clip(midi=True)
        slot = Slot(old_clip)
        new_clip = Clip(midi=True)
        slot.clip = new_clip
        harness = Harness(slot, old_clip)
        old_clip.notes_listener = harness.send_selected_clip_notes
        harness.start_step_seq()

        self.assertIsNone(old_clip.notes_listener)
        self.assertIs(new_clip.notes_listener.__self__, harness)
        self.assertEqual(harness.metadata_removed, [old_clip])
        self.assertEqual(harness.metadata_added, [new_clip])
        self.assertEqual(harness.sent, ["metadata", "notes", "flush"])
        self.assertIs(harness._step_seq_listener_clip, new_clip)
        self.assertIsNone(harness._last_selected_clip_notes_signature)

        slot.clip = None
        harness.sent = []
        harness.start_step_seq()
        self.assertEqual(harness.sent, ["metadata", "notes", "flush"])
        self.assertIsNone(harness._step_seq_listener_clip)
        self.assertIsNotNone(slot.has_listener)

    def test_drum_pad_listener_totals_are_balanced_and_disconnect_cleans_them(self):
        class Pad:
            def __init__(self):
                self.listener = None
                self.chains_listener = None

            def name_has_listener(self, listener):
                return self.listener == listener

            def add_name_listener(self, listener):
                self.listener = listener

            def remove_name_listener(self, listener):
                if self.listener == listener:
                    self.listener = None

            def chains_has_listener(self, listener):
                return self.chains_listener == listener

            def add_chains_listener(self, listener):
                self.chains_listener = listener

            def remove_chains_listener(self, listener):
                if self.chains_listener == listener:
                    self.chains_listener = None

        class View:
            def __init__(self):
                self.listener = None

            def selected_drum_pad_has_listener(self, listener):
                return self.listener == listener

            def add_selected_drum_pad_listener(self, listener):
                self.listener = listener

            def remove_selected_drum_pad_listener(self, listener):
                if self.listener == listener:
                    self.listener = None

        class Harness:
            _setup_drum_pad_listeners = extracted_method("_setup_drum_pad_listeners")
            _remove_drum_pad_name_listeners = extracted_method("_remove_drum_pad_name_listeners")
            _on_drum_pad_name_changed = extracted_method("_on_drum_pad_name_changed")
            _on_drum_pad_chains_changed = extracted_method("_on_drum_pad_chains_changed")

            def __init__(self):
                self._drum_rack_device = type("Rack", (), {
                    "drum_pads": [Pad(), Pad()], "view": View()
                })()
                self._drum_rack_device_listener_owner = self._drum_rack_device
                self._drum_pad_chain_listeners = {}
                self._drum_pad_names_refresh_scheduled = False
                self._last_drum_pad_names_payload = None
                self._performance_diagnostics = TapPerformanceDiagnostics(enabled=True)

            def _send_all_drum_pad_names(self):
                pass

            def _send_selected_drum_pad_number(self):
                pass

            def _queue_drum_pad_names_refresh(self):
                pass

        harness = Harness()
        harness._setup_drum_pad_listeners()
        self.assertEqual(
            harness._performance_diagnostics.snapshot()["listener_totals"],
            {"drum_pad": 5},
        )
        harness._remove_drum_pad_name_listeners()
        self.assertEqual(
            harness._performance_diagnostics.snapshot()["listener_totals"],
            {"drum_pad": 0},
        )
        self.assertTrue(all(pad.listener is None for pad in harness._drum_rack_device.drum_pads))
        self.assertTrue(all(pad.chains_listener is None for pad in harness._drum_rack_device.drum_pads))

    def test_drum_pad_chain_changes_coalesce_population_updates_and_clear_last_pad(self):
        class Pad:
            def __init__(self, note, name):
                self.note = note
                self.name = name
                self.chains = ()
                self.name_listener = None
                self.chains_listener = None

            def name_has_listener(self, listener):
                return self.name_listener == listener

            def add_name_listener(self, listener):
                self.name_listener = listener

            def remove_name_listener(self, listener):
                if self.name_listener == listener:
                    self.name_listener = None

            def chains_has_listener(self, listener):
                return self.chains_listener == listener

            def add_chains_listener(self, listener):
                self.chains_listener = listener

            def remove_chains_listener(self, listener):
                if self.chains_listener == listener:
                    self.chains_listener = None

        class View:
            def __init__(self):
                self.listener = None

            def selected_drum_pad_has_listener(self, listener):
                return self.listener == listener

            def add_selected_drum_pad_listener(self, listener):
                self.listener = listener

            def remove_selected_drum_pad_listener(self, listener):
                if self.listener == listener:
                    self.listener = None

        class Harness:
            _setup_drum_pad_listeners = extracted_method("_setup_drum_pad_listeners")
            _remove_drum_pad_name_listeners = extracted_method("_remove_drum_pad_name_listeners")
            _send_all_drum_pad_names = extracted_method("_send_all_drum_pad_names")
            _on_drum_pad_chains_changed = extracted_method("_on_drum_pad_chains_changed")
            _queue_drum_pad_names_refresh = extracted_method("_queue_drum_pad_names_refresh")

            def __init__(self):
                self.pads = [Pad(36, "Kick"), Pad(37, "Snare")]
                self._drum_rack_device = type("Rack", (), {
                    "drum_pads": self.pads,
                    "view": View(),
                })()
                self._drum_rack_device_listener_owner = self._drum_rack_device
                self._drum_pad_chain_listeners = {}
                self._drum_pad_names_refresh_scheduled = False
                self._last_drum_pad_names_payload = None
                self._remote_refresh_generation = 0
                self.scheduled = []
                self.sent = []

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _send_selected_drum_pad_number(self):
                pass

            def _send_sys_ex_message(self, payload, manufacturer_id):
                self.sent.append((payload, manufacturer_id))

            def _escape_sysex_string(self, value):
                return value

        harness = Harness()
        harness._setup_drum_pad_listeners()
        self.assertEqual(harness.sent[-1], ("", 0x11))
        self.assertTrue(all(pad.chains_listener is not None for pad in harness.pads))

        harness.pads[0].chains = (object(),)
        harness.pads[0].chains_listener()
        harness.pads[0].chains_listener()
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled.pop()[1]()
        self.assertEqual(harness.sent[-1], ("36,Kick", 0x11))

        harness.pads[0].chains = ()
        harness.pads[0].chains_listener()
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled.pop()[1]()
        self.assertEqual(harness.sent[-1], ("", 0x11))

        harness._remove_drum_pad_name_listeners()
        self.assertTrue(all(pad.chains_listener is None for pad in harness.pads))

    def test_nested_topology_refresh_is_coalesced_and_generation_guarded(self):
        class Harness:
            _on_selected_track_device_topology_changed = extracted_method(
                "_on_selected_track_device_topology_changed"
            )
            _queue_selected_track_device_topology_refresh = extracted_method(
                "_queue_selected_track_device_topology_refresh"
            )

            def __init__(self):
                self._selected_track_device_topology_refresh_scheduled = False
                self._remote_refresh_generation = 5
                self.scheduled = []
                self.invalidated = 0
                self.remote_flushes = 0
                self.device_refreshes = 0

            def _invalidate_track_sliced_simpler(self):
                self.invalidated += 1

            def _sync_selected_track_device_topology_listener(self):
                pass

            def _queue_remote_state_flush(self):
                self.remote_flushes += 1

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _on_device_changed(self):
                self.device_refreshes += 1

            def _debug_log(self, _message):
                pass

        harness = Harness()
        harness._on_selected_track_device_topology_changed()
        harness._on_selected_track_device_topology_changed()
        self.assertEqual(harness.invalidated, 2)
        self.assertEqual(harness.remote_flushes, 2)
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled[0][1]()
        self.assertEqual(harness.device_refreshes, 1)
        self.assertFalse(harness._selected_track_device_topology_refresh_scheduled)

        stale = Harness()
        stale._on_selected_track_device_topology_changed()
        stale._remote_refresh_generation += 1
        stale.scheduled[0][1]()
        self.assertEqual(stale.device_refreshes, 0)

    def test_nested_topology_refresh_does_not_duplicate_simpler_snapshot(self):
        class Harness:
            _on_selected_track_device_topology_changed = extracted_method(
                "_on_selected_track_device_topology_changed"
            )
            _queue_selected_track_device_topology_refresh = extracted_method(
                "_queue_selected_track_device_topology_refresh"
            )
            _queue_remote_state_flush = extracted_method("_queue_remote_state_flush")
            _flush_remote_state_updates = extracted_method("_flush_remote_state_updates")

            def __init__(self):
                self._selected_track_device_topology_refresh_scheduled = False
                self._remote_state_flush_scheduled = False
                self._remote_refresh_generation = 2
                self._track_simpler_slice_dirty = True
                self._group_state_dirty = False
                self.mixer_status = False
                self.scheduled = []
                self.sent = []

            def _invalidate_track_sliced_simpler(self):
                self._track_simpler_slice_dirty = True

            def _sync_selected_track_device_topology_listener(self):
                pass

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _send_track_simpler_slice_state(self, force=False):
                self._track_simpler_slice_dirty = False
                self.sent.append("simpler")

            def _send_group_fold_states_if_changed(self):
                self.sent.append("groups")

            def _set_up_mixer_controls(self):
                self.sent.append("mixer")

            def _on_device_changed(self):
                self.sent.append("device")
                self._send_track_simpler_slice_state(force=True)

            def _debug_log(self, _message):
                pass

        harness = Harness()
        harness._on_selected_track_device_topology_changed()
        self.assertEqual(len(harness.scheduled), 2)
        # The remote flush is queued first, but must defer Simpler because the
        # authoritative device refresh is still pending.
        harness.scheduled[0][1]()
        harness.scheduled[1][1]()
        self.assertEqual(harness.sent, ["device", "simpler"])

    def test_periodic_check_has_no_clip_slot_or_selected_track_scan(self):
        method = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_periodic_check"
        )
        calls = [
            child.func.attr
            for child in ast.walk(method)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
        ]
        self.assertNotIn("_update_clip_slots", calls)
        self.assertNotIn("_send_track_simpler_slice_state", calls)
        self.assertNotIn("_send_group_fold_states_if_changed", calls)

    def test_incremental_pencil_seeds_authored_layer_from_live_once(self):
        parameter = object()
        envelope = object()

        class Clip:
            def automation_envelope(self, requested_parameter):
                self.requested_parameter = requested_parameter
                return envelope

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()

        class Harness:
            _begin_automation_pencil_stroke = extracted_method(
                "_begin_automation_pencil_stroke"
            )

            def _finalize_automation_pencil_stroke(self):
                self._automation_pencil_stroke = None

            def song(self):
                view = type("View", (), {"highlighted_clip_slot": slot})()
                return type("Song", (), {"view": view})()

            def _current_connected_parameter_for_control(self, _control_index):
                return parameter

            def _parameter_is_automatable(self, _parameter):
                return True

            def _automation_write_state(self, _parameter):
                return (1, False)

            def _authored_automation_steps(self, _clip, _parameter, _control_index):
                return None

            def _automation_steps_from_envelope_events(self, *args):
                self.event_args = args
                return None

            def _automation_steps_from_envelope_samples(self, *args):
                self.sample_args = args
                return ((0.0, 0.125, 0.4, 0.0, 0, 0),)

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

        harness = Harness()
        harness._begin_automation_pencil_stroke(
            7,
            ["P", "B", "7", "3", "0.0", "4.0", "0.125", "0.03125"]
        )

        state = harness._automation_pencil_stroke
        self.assertTrue(state["had_authored_steps"])
        self.assertEqual(state["logical_steps"], ((0.0, 0.125, 0.4, 0.0, 0, 0),))
        self.assertEqual(harness.event_args[2:], (0.0, 4.0, 0.125))
        self.assertEqual(harness.sample_args[2:], (0.0, 4.0, 0.125))

    def test_exact_live_event_read_does_not_invent_baseline_points(self):
        class Envelope:
            def events_in_range(self, start, end):
                self.range = (start, end)
                return ()

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _parameter_normalized_value(self, _parameter):
                return 0.5

            def _debug_log(self, message):
                raise AssertionError(message)

        parameter = type("Parameter", (), {"min": -48.0, "max": 48.0})()
        envelope = Envelope()
        steps = Harness()._automation_steps_from_envelope_events(
            envelope, parameter, 1.0, 3.0, 0.03125
        )

        self.assertEqual(steps, ())
        self.assertEqual(envelope.range, (1.0, 4.0000001))

    def test_exact_live_event_read_preserves_all_four_curve_coefficients(self):
        controls = type("Controls", (), {
            "x1": 0.12,
            "y1": 0.34,
            "x2": 0.78,
            "y2": 0.91,
        })()
        event = type("Event", (), {
            "time": 1.25,
            "value": 9.6,
            "control_coefficients": controls,
        })()

        class Envelope:
            def events_in_range(self, _start, _end):
                return (event,)

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _parameter_normalized_value(self, _parameter):
                return 0.5

            def _debug_log(self, message):
                raise AssertionError(message)

        parameter = type("Parameter", (), {"min": -48.0, "max": 48.0})()
        steps = Harness()._automation_steps_from_envelope_events(
            Envelope(), parameter, 0.0, 4.0, 0.03125
        )
        self.assertEqual(
            steps,
            ((1.25, 0.03125, 0.6, 0.0, 0, 1, True, 0.12, 0.34, 0.78, 0.91),)
        )

    def test_exact_device_event_values_use_envelope_parameter_domain_without_losing_points(self):
        controls = type("Controls", (), {
            "x1": 0.1,
            "y1": 0.2,
            "x2": 0.7,
            "y2": 0.9,
        })()
        events = (
            type("Event", (), {
                "time": 1.0,
                "value": 632.5,
                "control_coefficients": controls,
            })(),
            type("Event", (), {
                "time": 2.0,
                "value": 10010.0,
                "control_coefficients": controls,
            })(),
        )

        class Envelope:
            def __init__(self):
                self.sampled_times = []

            def events_in_range(self, _start, _end):
                return events

            def value_at_time(self, time_value):
                self.sampled_times.append(time_value)
                return {1.0: 0.25, 2.0: 0.75}[time_value]

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        envelope = Envelope()
        steps = Harness()._automation_steps_from_envelope_events(
            envelope,
            type("Parameter", (), {"min": 0.0, "max": 1.0})(),
            0.0,
            4.0,
            0.03125
        )

        self.assertEqual([step[2] for step in steps], [0.25, 0.75])
        self.assertEqual(envelope.sampled_times, [1.0, 2.0])
        self.assertEqual(steps[0][7:], (0.1, 0.2, 0.7, 0.9))

    def test_exact_nonlinear_volume_events_use_live_envelope_conversion(self):
        controls = type("Controls", (), {
            "x1": 0.14,
            "y1": 0.28,
            "x2": 0.72,
            "y2": 0.86,
        })()
        events = tuple(
            type("Event", (), {
                "time": time_value,
                "value": value,
                "control_coefficients": controls,
            })()
            for time_value, value in ((1.0, 0.01), (2.0, 1.0))
        )

        class Envelope:
            def __init__(self):
                self.sampled_times = []

            def events_in_range(self, _start, _end):
                return events

            def value_at_time(self, time_value):
                self.sampled_times.append(time_value)
                # Live converts the stored gain to its fader/control domain.
                return {1.0: 0.25, 2.0: 0.85}[time_value]

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        envelope = Envelope()
        parameter = type("Parameter", (), {
            "min": 0.0,
            "max": 1.0,
            "value": 1.0,
        })()
        steps = Harness()._automation_steps_from_envelope_events(
            envelope, parameter, 0.0, 4.0, 0.03125
        )

        self.assertEqual([step[2] for step in steps], [0.25, 0.85])
        self.assertEqual(envelope.sampled_times, [1.0, 2.0])
        self.assertEqual(steps[0][7:], (0.14, 0.28, 0.72, 0.86))

    def test_transformed_same_time_events_keep_both_sides_of_vertical_boundary(self):
        controls = type("Controls", (), {
            "x1": 0.5,
            "y1": 0.5,
            "x2": 0.5,
            "y2": 0.5,
        })()
        events = tuple(
            type("Event", (), {
                "time": 1.0,
                "value": value,
                "control_coefficients": controls,
            })()
            for value in (20.0, 20000.0)
        )

        class Envelope:
            def events_in_range(self, _start, _end):
                return events

            def value_at_time(self, time_value):
                return 0.2 if time_value < 1.0 else 0.8

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        steps = Harness()._automation_steps_from_envelope_events(
            Envelope(),
            type("Parameter", (), {"min": 0.0, "max": 1.0})(),
            0.0,
            4.0,
            0.03125
        )

        self.assertEqual([step[2] for step in steps], [0.2, 0.8])
        self.assertEqual([step[0] for step in steps], [1.0, 1.0])

    def test_same_time_event_sampling_preserves_negative_domains(self):
        controls = type("Controls", (), {
            "x1": 0.5,
            "y1": 0.5,
            "x2": 0.5,
            "y2": 0.5,
        })()
        events = tuple(
            type("Event", (), {
                "time": -1.0,
                "value": value,
                "control_coefficients": controls,
            })()
            for value in (0.2, 0.8)
        )

        class Envelope:
            def __init__(self):
                self.sampled_times = []

            def events_in_range(self, _start, _end):
                return events

            def value_at_time(self, time_value):
                self.sampled_times.append(time_value)
                return 0.2 if time_value < -1.0 else 0.8

        class Harness:
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        envelope = Envelope()
        steps = Harness()._automation_steps_from_envelope_events(
            envelope,
            type("Parameter", (), {"min": 0.0, "max": 1.0})(),
            -2.0,
            4.0,
            0.03125
        )

        self.assertEqual([step[2] for step in steps], [0.2, 0.8])
        self.assertLess(envelope.sampled_times[0], 0.0)

    def test_same_time_event_order_preserves_lives_returned_vertical_direction(self):
        low_controls = type("Controls", (), {
            "x1": 0.1, "y1": 0.2, "x2": 0.3, "y2": 0.4,
        })()
        high_controls = type("Controls", (), {
            "x1": 0.9, "y1": 0.8, "x2": 0.7, "y2": 0.6,
        })()
        low_event = type("Event", (), {
            "time": 1.0, "value": 0.2, "control_coefficients": low_controls,
        })()
        high_event = type("Event", (), {
            "time": 1.0, "value": 0.8, "control_coefficients": high_controls,
        })()

        class Envelope:
            def __init__(self, before, after, events):
                self.before = before
                self.after = after
                self.events = events
                self.value_calls = []

            def events_in_range(self, _start, _end):
                return self.events

            def value_at_time(self, time_value):
                self.value_calls.append(time_value)
                return self.before if time_value < 1.0 else self.after

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _ordered_same_time_automation_events = extracted_method(
                "_ordered_same_time_automation_events"
            )
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        parameter = type("Parameter", (), {"min": 0.0, "max": 1.0})()
        rising_envelope = Envelope(0.2, 0.8, (low_event, high_event))
        rising = Harness()._automation_steps_from_envelope_events(
            rising_envelope,
            parameter, 0.0, 2.0, 0.03125
        )
        self.assertEqual([step[2] for step in rising], [0.2, 0.8])
        self.assertEqual([step[7] for step in rising], [0.1, 0.9])
        self.assertEqual(len(rising_envelope.value_calls), 2)

        falling_envelope = Envelope(0.8, 0.2, (high_event, low_event))
        falling = Harness()._automation_steps_from_envelope_events(
            falling_envelope,
            parameter, 0.0, 2.0, 0.03125
        )
        for actual, expected in zip((step[2] for step in falling), (0.8, 0.2)):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual([step[7] for step in falling], [0.9, 0.1])
        self.assertEqual(len(falling_envelope.value_calls), 2)

    def test_same_time_order_and_outgoing_coefficients_survive_a_misleading_post_sample(self):
        low_controls = type("Controls", (), {
            "x1": 0.1, "y1": 0.2, "x2": 0.3, "y2": 0.4,
        })()
        outgoing_controls = type("Controls", (), {
            "x1": 0.0, "y1": 1.0, "x2": 0.0, "y2": 1.0,
        })()
        low_event = type("Event", (), {
            "time": 1.0, "value": 0.2, "control_coefficients": low_controls,
        })()
        high_event = type("Event", (), {
            "time": 1.0, "value": 0.8, "control_coefficients": outgoing_controls,
        })()

        class Envelope:
            def __init__(self):
                self.sampled_times = []

            def events_in_range(self, _start, _end):
                return (low_event, high_event)

            def value_at_time(self, time_value):
                self.sampled_times.append(time_value)
                if time_value < 1.0:
                    return 0.2
                # The outgoing leading-corner curve has already reached the
                # following low point just after the boundary. Event order and
                # coefficients remain authoritative, while a prior raw-value
                # match restores the known vertical sides.
                return 0.1

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _ordered_same_time_automation_events = extracted_method(
                "_ordered_same_time_automation_events"
            )
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )
            _automation_steps_preserving_unchanged_vertical_values = extracted_method(
                "_automation_steps_preserving_unchanged_vertical_values"
            )
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _debug_log(self, message):
                raise AssertionError(message)

        envelope = Envelope()
        harness = Harness()
        sampled_steps = harness._automation_steps_from_envelope_events(
            envelope,
            type("Parameter", (), {"min": 0.0, "max": 1.0})(),
            0.0,
            2.0,
            0.03125
        )
        current_records = (
            (1.0, 0.2, 0.1, 0.2, 0.3, 0.4),
            (1.0, 0.8, 0.0, 1.0, 0.0, 1.0),
        )
        previous_steps = (
            tuple(list(sampled_steps[0][:2]) + [0.2] + list(sampled_steps[0][3:])),
            tuple(list(sampled_steps[1][:2]) + [0.8] + list(sampled_steps[1][3:])),
        )
        previous_records = (
            (1.0, 0.2, 0.1, 0.2, 0.3, 0.4),
            (1.0, 0.8, 0.5, 0.5, 0.5, 0.5),
        )
        steps = harness._automation_steps_preserving_unchanged_vertical_values(
            sampled_steps,
            current_records,
            previous_steps,
            previous_records
        )

        self.assertEqual([step[2] for step in steps], [0.2, 0.8])
        self.assertEqual([step[7] for step in steps], [0.1, 0.0])
        self.assertEqual(len(envelope.sampled_times), 2)
        self.assertTrue(any(time_value > 1.0 for time_value in envelope.sampled_times))

        changed_records = (
            current_records[0],
            (1.0, 0.7, 0.0, 1.0, 0.0, 1.0),
        )
        changed = harness._automation_steps_preserving_unchanged_vertical_values(
            sampled_steps,
            changed_records,
            previous_steps,
            previous_records
        )
        self.assertEqual([step[2] for step in changed], [0.2, 0.1])

    def test_exact_event_writer_creates_right_to_left_so_live_retains_outgoing_curves(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _write_exact_automation_events_to_envelope = extracted_method(
                "_write_exact_automation_events_to_envelope"
            )

            def __init__(self):
                self.created = []

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_steps_use_exact_events(self, _steps):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: step[0]))

            def _parameter_target_value_from_normalized(self, parameter, value):
                return parameter.min + ((parameter.max - parameter.min) * value)

            def _create_automation_event(self, _envelope, time_value, raw_value, step):
                self.created.append((time_value, raw_value, step[4]))

            def _debug_log(self, message):
                raise AssertionError(message)

        steps = (
            (1.0, 0.1, 0.2, 0.0, 1, 1, True, 0.2, 0.8, 0.7, 0.9),
            (1.0, 0.1, 0.4, 0.0, 3, 2, True, 0.5, 0.5, 0.5, 0.5),
            (2.0, 0.1, 0.8, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
        )
        envelope = Envelope()
        harness = Harness()
        self.assertTrue(
            harness._write_exact_automation_events_to_envelope(
                envelope,
                type("Parameter", (), {"min": -48.0, "max": 48.0})(),
                0.0,
                4.0,
                steps
            )
        )
        self.assertEqual(
            [(time_value, step_id) for time_value, _raw_value, step_id in harness.created],
            [(2.0, 2), (1.0, 1), (1.0, 3)]
        )
        for (_, actual, _), expected in zip(harness.created, (28.8, -28.8, -9.6)):
            self.assertAlmostEqual(actual, expected)

    def test_exact_event_writer_corrects_a_live_runtime_that_prepends_same_time_events(self):
        class Envelope:
            def __init__(self):
                self.events = []
                self.deletes = []
                self.read_count = 0
                self.operations = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.operations.append(("delete", start, end))
                self.events = [event for event in self.events if not start <= event.time <= end]

            def events_in_range(self, start, end):
                self.read_count += 1
                return tuple(event for event in self.events if start <= event.time <= end)

        class Harness:
            _write_exact_automation_events_to_envelope = extracted_method(
                "_write_exact_automation_events_to_envelope"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_steps_use_exact_events(self, _steps):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, raw_value, step):
                # Simulate a Live binding that prepends equal-time creations.
                envelope.operations.append(("create", time_value, step[5]))
                envelope.events.insert(0, type("Event", (), {
                    "time": time_value,
                    "value": raw_value,
                    "order": step[5],
                })())

            def _debug_log(self, message):
                raise AssertionError(message)

        for first_value, second_value in ((0.2, 0.8), (0.8, 0.2)):
            steps = (
                (0.5, 0.1, 0.1, 0.0, 3, 1, True, 0.2, 0.8, 0.7, 0.9),
                (1.0, 0.1, first_value, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
                (1.0, 0.1, second_value, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
            )
            envelope = Envelope()
            harness = Harness()
            self.assertTrue(
                harness._write_exact_automation_events_to_envelope(
                    envelope,
                    type("Parameter", (), {"min": 0.0, "max": 1.0})(),
                    0.0,
                    2.0,
                    steps
                )
            )
            self.assertEqual(
                [(event.time, event.value) for event in envelope.events],
                [(0.5, 0.1), (1.0, first_value), (1.0, second_value)]
            )
            self.assertEqual(len(envelope.deletes), 2)
            self.assertEqual(envelope.read_count, 1)
            self.assertEqual(harness._last_exact_automation_range_write_passes, 2)
            self.assertEqual(harness._last_exact_automation_range_reversed_groups, 1)
            delete_indexes = [
                index for index, operation in enumerate(envelope.operations)
                if operation[0] == "delete"
            ]
            self.assertEqual(delete_indexes, [0, 4])
            self.assertTrue(all(
                operation[0] == "create"
                for operation in envelope.operations[delete_indexes[-1] + 1:]
            ))

    def test_new_device_envelope_defers_full_write_like_the_first_pencil_point(self):
        envelope = object()

        class Clip:
            def __init__(self, mutations):
                self.mutations = mutations

            def create_automation_envelope(self, _parameter):
                self.mutations.append("create_envelope")
                return envelope

        class Harness:
            AUTOMATION_EXACT_NEW_ENVELOPE_SETTLE_TICKS = 2
            AUTOMATION_EXACT_VERTICAL_TIME_SPACING = 0.00002
            _handle_exact_automation_full_write = extracted_method(
                "_handle_exact_automation_full_write"
            )
            _exact_automation_time_groups = extracted_method(
                "_exact_automation_time_groups"
            )
            _spread_exact_automation_verticals = extracted_method(
                "_spread_exact_automation_verticals"
            )

            def __init__(self):
                self.scheduled = []
                self.performed = 0
                self.errors = []
                self.mutations = []
                self._automation_exact_stream = None
                self.parameter = object()
                self.context = {
                    "clip": Clip(self.mutations),
                    "device_param": self.parameter,
                    "control_index": 0,
                    "domain": (0.0, 4.0),
                }

            def _begin_undo_step(self):
                self.mutations.append("begin_undo")
                return True

            def _end_undo_step(self, _started):
                self.mutations.append("end_undo")

            def _fail_exact_automation_full_write(self, _state):
                raise AssertionError("no previous write should exist")

            def _automation_payload_checksum(self, _payload):
                return 0

            def _resolve_automation_context(self, _token, _revision):
                return self.context, None, (), "REV", "ok"

            def _automation_step_from_entry(self, _entry, domain=None, fallback_order=0):
                return (0.0, 0.1, 0.25, 0.0, 1, fallback_order, True, 0.5, 0.5, 0.5, 0.5)

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _automation_write_state(self, _parameter):
                return (0, False)

            def _automation_envelope_supports_point_events(self, candidate):
                return candidate is envelope

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_exact_automation_full_write(self, _state):
                self.performed += 1

            def _automation_trace(self, *_arguments):
                pass

            def _automation_write_error_response(self, *args, **kwargs):
                self.errors.append((args, kwargs))

        fields = [
            "F", "0", "CTX", "REV", "0", "4", "0.1",
            "entry", "1", "00000000", "9",
        ]
        harness = Harness()
        harness._handle_exact_automation_full_write(fields)

        self.assertEqual(harness.performed, 0)
        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.scheduled[0][0], 2)
        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.mutations, ["begin_undo", "create_envelope"])
        self.assertTrue(harness._automation_exact_stream["undo_step_started"])
        harness.scheduled[0][1]()
        self.assertEqual(harness.performed, 1)

    def test_exact_shape_is_validated_before_one_coupled_single_pass(self):
        class Envelope:
            def __init__(self):
                self.events = []
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

        class Clip:
            def __init__(self, target_envelope):
                self.target_envelope = target_envelope
                self.create_calls = 0

            def create_automation_envelope(self, _parameter):
                self.create_calls += 1
                return self.target_envelope

        class Harness(AutomationTraceSupport):
            AUTOMATION_REPEATING_PATTERN_MAX_EXPANDED_EVENTS = 262144
            AUTOMATION_EXACT_NEW_ENVELOPE_SETTLE_TICKS = 2
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            AUTOMATION_EXACT_VERTICAL_TIME_SPACING = 0.00002
            AUTOMATION_EXACT_STREAM_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _handle_exact_automation_stream = extracted_method(
                "_handle_exact_automation_stream"
            )
            _automation_step_from_compact_stream_entry = extracted_method(
                "_automation_step_from_compact_stream_entry"
            )
            _automation_group_has_non_linear_controls = extracted_method(
                "_automation_group_has_non_linear_controls"
            )
            _linear_exact_automation_group = extracted_method(
                "_linear_exact_automation_group"
            )
            _perform_streamed_exact_automation_step = extracted_method(
                "_perform_streamed_exact_automation_step"
            )
            _delete_streamed_exact_automation_group = extracted_method(
                "_delete_streamed_exact_automation_group"
            )
            _streamed_exact_automation_range_is_empty = extracted_method(
                "_streamed_exact_automation_range_is_empty"
            )
            _verify_streamed_exact_automation_clear = extracted_method(
                "_verify_streamed_exact_automation_clear"
            )
            _verify_streamed_exact_automation_step = extracted_method(
                "_verify_streamed_exact_automation_step"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )
            _spread_exact_automation_verticals = extracted_method(
                "_spread_exact_automation_verticals"
            )
            _exact_automation_time_groups = extracted_method(
                "_exact_automation_time_groups"
            )
            _perform_exact_automation_full_write = extracted_method(
                "_perform_exact_automation_full_write"
            )
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )

            def __init__(self):
                self._automation_exact_stream = None
                self._automation_trace_pending_transfer = None
                self.begin_calls = 0
                self.end_calls = 0
                self.scheduled = []
                self.errors = []
                self.failed = False
                self.reenable_calls = 0

            def _resolve_automation_context(self, _token, _revision):
                return ({
                    "control_index": 2,
                    "clip": clip,
                    "device_param": object(),
                    "domain": (0.0, 2.0),
                }, None, (), "REV", "ok")

            def _finalize_automation_pencil_stroke(self):
                pass

            def _automation_write_state(self, _parameter):
                return (0, False)

            def _restore_written_automation(self, _parameter, before):
                self.restore_before = before
                self.reenable_calls += 1

            def _automation_envelope_supports_point_events(self, candidate):
                return candidate is envelope

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _refresh_exact_automation_write_envelope(self, state, allow_create=False):
                return state["envelope"]

            def _begin_undo_step(self):
                self.begin_calls += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_calls += 1

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, target, time_value, raw_value, step):
                controls = type("Controls", (), {
                    "x1": step[7], "y1": step[8],
                    "x2": step[9], "y2": step[10],
                })()
                event = type("Event", (), {
                    "time": time_value,
                    "value": raw_value,
                    "coefficients": step[7:11],
                    "control_coefficients": controls,
                })()
                # Live prepends at an occupied timestamp. Its handler creates
                # vertical groups in reverse so their settled order matches
                # the authored pair on the first pass.
                insertion_index = next((
                    index for index, existing in enumerate(target.events)
                    if abs(existing.time - time_value) <= 0.000001
                ), len(target.events))
                target.events.insert(insertion_index, event)
                target.events.sort(key=lambda candidate: candidate.time)

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _automation_payload_checksum(self, value):
                checksum = 2166136261
                for byte in value.encode("utf-8"):
                    checksum ^= byte
                    checksum = (checksum * 16777619) & 0xFFFFFFFF
                return checksum

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _verify_exact_automation_full_write(self, _state):
                pass

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _automation_write_error_response(self, *args, **kwargs):
                self.errors.append((args, kwargs))

            def _debug_log(self, _message):
                pass

        left = "0.000000:0.500000:0.333333333:0.523598776:0.666666667:1.000000000"
        vertical_low = "1.000000:0.000000"
        vertical_high = "1.000000:1.000000"
        right = "2.000000:0.500000:0.250000000:0.250000000:0.750000000:0.750000000"
        wire_entries = ",".join((left, vertical_low, vertical_high, right))
        envelope = Envelope()
        clip = Clip(envelope)
        harness = Harness()
        header = [
            "S", "12", "2", "CTX", "REV", "0", "2", "0.01",
            "4", "3", "2",
        ]
        checksum = harness._automation_payload_checksum(
            "|".join(header + [wire_entries])
        )
        corrupted = Harness()
        corrupted._handle_exact_automation_stream(
            header + ["{:08X}".format(checksum ^ 1), wire_entries]
        )
        self.assertEqual(corrupted.scheduled, [])
        self.assertTrue(corrupted.errors)
        self.assertEqual(envelope.deletes, [])
        self.assertEqual(envelope.events, [])

        harness._handle_exact_automation_stream(
            header + ["{:08X}".format(checksum), wire_entries]
        )
        self.assertEqual(harness.begin_calls, 0)
        self.assertEqual(envelope.deletes, [])
        self.assertEqual(envelope.events, [])
        self.assertEqual(clip.create_calls, 1)
        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.scheduled[0][0], 2)

        harness.scheduled.pop(0)[1]()
        self.assertEqual(harness.begin_calls, 1)
        self.assertEqual(len(envelope.deletes), 1)
        self.assertEqual(envelope.events, [])

        # The full-range clear gets one empty callback, then all micro-spread
        # events and their real coefficients are authored exactly once.
        harness.scheduled.pop(0)[1]()
        self.assertEqual(
            [(event.time, event.value) for event in envelope.events],
            [(0.0, 0.5), (0.99998, 0.0), (1.0, 1.0), (2.0, 0.5)],
        )
        right_event = next(event for event in envelope.events if event.time == 2.0)
        self.assertEqual(
            right_event.coefficients,
            (0.25, 0.25, 0.75, 0.75),
        )
        left_event = next(event for event in envelope.events if event.time == 0.0)
        self.assertEqual(left_event.coefficients, (
            0.333333333, 0.523598776, 0.666666667, 1.0,
        ))
        self.assertEqual(harness.reenable_calls, 1)
        self.assertEqual(harness.restore_before, (0, False))
        self.assertEqual(harness.end_calls, 1)
        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.scheduled[0][0], 2)
        self.assertFalse(harness.failed)
        self.assertEqual(harness.errors, [])
        trace_stages = [stage for _transaction, stage, _details in harness.traces]
        self.assertIn("payload_valid", trace_stages)
        self.assertIn("full_vertical_spread", trace_stages)
        self.assertIn("full_range_clear", trace_stages)
        self.assertIn("full_single_pass_write", trace_stages)

    def test_malformed_exact_shape_cancels_an_active_write_without_mutating(self):
        class Harness(AutomationTraceSupport):
            _handle_exact_automation_stream = extracted_method(
                "_handle_exact_automation_stream"
            )

            def __init__(self):
                self._automation_exact_stream = {"stream_id": "12"}
                self.failed = []
                self.pencil_finalized = 0

            def _finalize_automation_pencil_stroke(self):
                self.pencil_finalized += 1

            def _fail_exact_automation_full_write(self, state):
                self.failed.append(state)

        harness = Harness()
        harness._handle_exact_automation_stream(["S", "X", "12"])
        self.assertEqual(harness.failed, [harness._automation_exact_stream])
        self.assertEqual(harness.pencil_finalized, 1)
        self.assertEqual(harness.traces[-1][1], "payload_reject")

    def test_streamed_shape_waits_and_rewrites_a_wrong_device_value_before_advancing(self):
        class Parameter:
            min = 20.0
            max = 120.0

        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, time_value, value):
                self.time = time_value
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                self.events = [Event(0.5, 20.0)]
                self.deletes = []

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

        class Harness(AutomationTraceSupport):
            AUTOMATION_EXACT_STREAM_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _verify_streamed_exact_automation_step = extracted_method(
                "_verify_streamed_exact_automation_step"
            )
            _delete_streamed_exact_automation_group = extracted_method(
                "_delete_streamed_exact_automation_group"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

            def __init__(self):
                self._automation_exact_stream = None
                self.scheduled = []
                self.failed = False

            def _refresh_exact_automation_write_envelope(self, state, allow_create=False):
                return state["envelope"]

            def _parameter_target_value_from_normalized(self, parameter, normalized):
                return parameter.min + ((parameter.max - parameter.min) * normalized)

            def _create_automation_event(self, envelope, time_value, raw_value, step):
                envelope.events.append(Event(time_value, raw_value))

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_streamed_exact_automation_step(self, _state):
                pass

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

        group = ((
            0.5, 0.1, 0.75, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        ),)
        envelope = Envelope()
        state = {
            "stream_id": "12",
            "context": {"device_param": Parameter()},
            "envelope": envelope,
            "write_start": 0.0,
            "write_end": 1.0,
            "time_groups": (group,),
            "pending_group": group,
            "pending_phase": "points",
            "pending_group_index": 0,
            "pending_settle_polls": 0,
            "pending_write_attempts": 1,
            "point_group_index": 0,
            "curve_group_index": 0,
            "stream_phase": "points",
            "group_creation_reversed": {},
            "completed": False,
        }
        harness = Harness()
        harness._automation_exact_stream = state

        harness._verify_streamed_exact_automation_step(state)
        self.assertEqual(state["point_group_index"], 0)
        self.assertEqual(state["pending_settle_polls"], 1)
        self.assertEqual(envelope.deletes, [])
        harness.scheduled.pop(0)[1]()
        self.assertEqual(state["pending_settle_polls"], 2)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(state["pending_write_attempts"], 2)
        self.assertEqual(len(envelope.deletes), 1)
        self.assertEqual([event.value for event in envelope.events], [95.0])
        self.assertEqual(state["point_group_index"], 0)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(state["point_group_index"], 1)
        self.assertIsNone(state["pending_group"])
        self.assertFalse(harness.failed)

    def test_streamed_square_reverses_creation_only_after_stored_order_disagrees(self):
        class Parameter:
            min = 20.0
            max = 120.0

        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, value):
                self.time = 0.5
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                self.events = [Event(110.0), Event(30.0)]

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

            def delete_events_in_range(self, start, end):
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

        class Harness(AutomationTraceSupport):
            AUTOMATION_EXACT_STREAM_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _verify_streamed_exact_automation_step = extracted_method(
                "_verify_streamed_exact_automation_step"
            )
            _delete_streamed_exact_automation_group = extracted_method(
                "_delete_streamed_exact_automation_group"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

            def __init__(self):
                self._automation_exact_stream = None
                self.scheduled = []
                self.failed = False

            def _refresh_exact_automation_write_envelope(self, state, allow_create=False):
                return state["envelope"]

            def _parameter_target_value_from_normalized(self, parameter, normalized):
                return parameter.min + ((parameter.max - parameter.min) * normalized)

            def _create_automation_event(self, envelope, _time, raw_value, _step):
                # Model the Live binding that exposes equal-time events in the
                # opposite order from their create_event calls.
                envelope.events.insert(0, Event(raw_value))

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_streamed_exact_automation_step(self, _state):
                pass

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

        group = (
            (0.5, 0.1, 0.1, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (0.5, 0.1, 0.9, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
        )
        state = {
            "stream_id": "13",
            "context": {"device_param": Parameter()},
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 1.0,
            "time_groups": (group,),
            "pending_group": group,
            "pending_phase": "points",
            "pending_group_index": 0,
            "pending_settle_polls": 2,
            "pending_write_attempts": 1,
            "point_group_index": 0,
            "curve_group_index": 0,
            "stream_phase": "points",
            "group_creation_reversed": {},
            "completed": False,
        }
        harness = Harness()
        harness._automation_exact_stream = state

        harness._verify_streamed_exact_automation_step(state)
        self.assertTrue(state["group_creation_reversed"][0.5])
        self.assertEqual([event.value for event in state["envelope"].events], [30.0, 110.0])
        self.assertEqual(state["point_group_index"], 0)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(state["point_group_index"], 1)
        self.assertFalse(harness.failed)

    def test_streamed_shape_retries_a_full_clear_that_live_did_not_accept(self):
        class Event:
            time = 0.5

        class Envelope:
            def __init__(self):
                self.events = [Event()]
                self.delete_calls = 1

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

            def delete_events_in_range(self, _start, _end):
                self.delete_calls += 1
                self.events = []

        class Harness(AutomationTraceSupport):
            AUTOMATION_EXACT_STREAM_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _streamed_exact_automation_range_is_empty = extracted_method(
                "_streamed_exact_automation_range_is_empty"
            )
            _verify_streamed_exact_automation_clear = extracted_method(
                "_verify_streamed_exact_automation_clear"
            )

            def __init__(self):
                self._automation_exact_stream = None
                self.scheduled = []
                self.failed = False
                self.performed = False

            def _refresh_exact_automation_write_envelope(self, state, allow_create=False):
                return state["envelope"]

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_streamed_exact_automation_step(self, _state):
                self.performed = True

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

        state = {
            "stream_id": "14",
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 1.0,
            "clear_settle_polls": 2,
            "clear_write_attempts": 1,
            "completed": False,
        }
        harness = Harness()
        harness._automation_exact_stream = state

        harness._verify_streamed_exact_automation_clear(state)
        self.assertEqual(state["clear_write_attempts"], 2)
        self.assertEqual(state["envelope"].delete_calls, 2)
        self.assertFalse(harness.performed)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled.pop(0)[1]()
        self.assertTrue(harness.performed)
        self.assertFalse(harness.failed)

    def test_full_write_spreads_descending_event_groups_across_live_ticks(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Envelope:
            def __init__(self):
                self.events = []
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [event for event in self.events if not start <= event.time <= end]

            def events_in_range(self, start, end):
                return tuple(event for event in self.events if start <= event.time <= end)

        class Harness:
            AUTOMATION_EXACT_EVENT_BATCH_SIZE = 1
            AUTOMATION_EXACT_EVENT_BATCH_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _perform_exact_automation_full_write = extracted_method(
                "_perform_exact_automation_full_write"
            )
            _verify_exact_automation_full_batch = extracted_method(
                "_verify_exact_automation_full_batch"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )

            def __init__(self):
                self.scheduled = []
                self.failed = False
                self.begin_calls = 0
                self.end_calls = 0
                self.audit_calls = 0

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _begin_undo_step(self):
                self.begin_calls += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_calls += 1

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, raw_value, step):
                controls = type("Controls", (), {
                    "x1": step[7], "y1": step[8], "x2": step[9], "y2": step[10],
                })()
                envelope.events.append(type("Event", (), {
                    "time": time_value,
                    "value": raw_value,
                    "control_coefficients": controls,
                })())

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

            def _verify_exact_automation_full_write(self, _state):
                self.audit_calls += 1

        steps = tuple(
            (time_value, 0.1, value, 0.0, index, index, True, 0.5, 0.5, 0.5, 0.5)
            for index, (time_value, value) in enumerate(((2.0, 0.8), (1.0, 0.4), (0.0, 0.2)), 1)
        )
        envelope = Envelope()
        state = {
            "context": {"clip": object(), "device_param": object()},
            "envelope": envelope,
            "write_start": 0.0,
            "write_end": 2.0,
            "time_groups": tuple((step,) for step in steps),
            "next_group_index": 0,
            "active_batch": (),
            "batch_settle_polls": 0,
            "group_creation_reversed": {},
            "cleared": False,
            "undo_step_started": False,
            "completed": False,
        }
        harness = Harness()
        harness._perform_exact_automation_full_write(state)

        self.assertEqual([event.time for event in envelope.events], [2.0])
        self.assertEqual(len(envelope.deletes), 1)
        self.assertEqual(harness.begin_calls, 1)
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled.pop(0)[1]()
        self.assertEqual([event.time for event in envelope.events], [2.0, 1.0])
        self.assertEqual(len(harness.scheduled), 1)
        harness.scheduled.pop(0)[1]()
        self.assertEqual([event.time for event in envelope.events], [2.0, 1.0, 0.0])
        self.assertFalse(harness.failed)

        # Finish the last batch. The attempt must close before its final audit
        # is scheduled, so commit-time coefficient loss cannot remain hidden.
        self.assertEqual(harness.end_calls, 0)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(harness.end_calls, 1)
        self.assertEqual(harness.audit_calls, 0)
        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.scheduled[0][0], 2)
        harness.scheduled.pop(0)[1]()
        self.assertEqual(harness.audit_calls, 1)

        # A structural settled-read replay starts a fresh committed attempt.
        state["cleared"] = False
        state["next_group_index"] = 0
        state["awaiting_final_audit"] = False
        harness.scheduled = []
        harness._perform_exact_automation_full_write(state)
        self.assertEqual(harness.begin_calls, 2)

    def test_full_shape_clears_once_then_writes_every_group_in_one_callback(self):
        class Envelope:
            def __init__(self):
                self.events = []
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

        class Harness:
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _perform_exact_automation_full_write = extracted_method(
                "_perform_exact_automation_full_write"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )

            def __init__(self):
                self.scheduled = []
                self.begin_calls = 0
                self.end_calls = 0
                self.audit_calls = 0

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _begin_undo_step(self):
                self.begin_calls += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_calls += 1

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, raw_value, _step):
                envelope.events.append(type("Event", (), {
                    "time": time_value,
                    "value": raw_value,
                })())

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _verify_exact_automation_full_write(self, _state):
                self.audit_calls += 1

            def _fail_exact_automation_full_write(self, _state):
                raise AssertionError("write should not fail")

            def _retry_exact_automation_full_write(self, _state, status):
                raise AssertionError(status)

            def _automation_trace(self, *_arguments):
                pass

            def _debug_log(self, message):
                raise AssertionError(message)

        steps = tuple(
            (time_value, 0.1, value, 0.0, index, index, True,
             0.5, 0.5, 0.5, 0.5)
            for index, (time_value, value) in enumerate(
                ((2.0, 0.8), (1.0, 0.4), (0.0, 0.2)), 1
            )
        )
        envelope = Envelope()
        state = {
            "context": {"clip": object(), "device_param": object()},
            "envelope": envelope,
            "write_start": 0.0,
            "write_end": 2.0,
            "write_intervals": ((0.0, 2.0),),
            "time_groups": tuple((step,) for step in steps),
            "next_group_index": 0,
            "group_creation_reversed": {},
            "single_pass_full": True,
            "cleared": False,
            "undo_step_attempted": False,
            "undo_step_started": False,
            "awaiting_final_audit": False,
            "automation_before": None,
            "write_token": "shape",
            "completed": False,
        }
        harness = Harness()
        harness._perform_exact_automation_full_write(state)

        self.assertEqual(envelope.events, [])
        self.assertEqual(len(envelope.deletes), 1)
        self.assertEqual(harness.begin_calls, 1)
        self.assertEqual([(ticks) for ticks, _callback in harness.scheduled], [1])

        harness.scheduled.pop(0)[1]()
        self.assertEqual([event.time for event in envelope.events], [2.0, 1.0, 0.0])
        self.assertEqual(harness.end_calls, 1)
        self.assertEqual(harness.audit_calls, 0)
        self.assertEqual([(ticks) for ticks, _callback in harness.scheduled], [2])

        harness.scheduled.pop(0)[1]()
        self.assertEqual(harness.audit_calls, 1)

    def test_delta_writer_clears_only_its_disjoint_affected_intervals(self):
        class Event:
            def __init__(self, time_value):
                self.time = time_value

        class Envelope:
            def __init__(self):
                self.events = [Event(value) for value in (0.0, 1.0, 2.0, 3.0)]
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

        class Harness:
            AUTOMATION_EXACT_EVENT_BATCH_SIZE = 1
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _perform_exact_automation_full_write = extracted_method(
                "_perform_exact_automation_full_write"
            )
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )

            def __init__(self):
                self.scheduled = []

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _verify_exact_automation_full_write(self, _state):
                pass

            def _fail_exact_automation_full_write(self, _state):
                raise AssertionError("write should not fail")

            def _debug_log(self, message):
                raise AssertionError(message)

        envelope = Envelope()
        state = {
            "context": {"clip": object(), "device_param": object()},
            "envelope": envelope,
            "write_start": 0.9,
            "write_end": 3.1,
            "write_intervals": ((0.9, 1.1), (2.9, 3.1)),
            "time_groups": (),
            "next_group_index": 0,
            "active_batch": (),
            "batch_settle_polls": 0,
            "group_creation_reversed": {},
            "cleared": False,
            "undo_step_started": False,
            "automation_before": None,
            "completed": False,
        }

        Harness()._perform_exact_automation_full_write(state)

        self.assertEqual([event.time for event in envelope.events], [0.0, 2.0])
        self.assertEqual(len(envelope.deletes), 2)
        self.assertEqual(envelope.deletes[0][0], 0.9)
        self.assertEqual(envelope.deletes[1][0], 2.9)

    def test_phase_endpoint_and_following_vertical_use_separate_callbacks(self):
        class Envelope:
            def __init__(self):
                self.events = []

            def delete_events_in_range(self, _start, _end):
                self.events = []

        class Harness:
            AUTOMATION_EXACT_EVENT_BATCH_SIZE = 4
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _perform_exact_automation_full_write = extracted_method(
                "_perform_exact_automation_full_write"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )

            def __init__(self):
                self.scheduled = []

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _begin_undo_step(self):
                return True

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, raw_value, step):
                envelope.events.append((time_value, raw_value, step[7:11]))

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _fail_exact_automation_full_write(self, _state):
                raise AssertionError("write should not fail")

            def _debug_log(self, message):
                raise AssertionError(message)

        endpoint = (
            4.0, 0.1, 0.4, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        vertical = (
            (3.494201, 0.1, 0.2, 0.0, 2, 2, True,
             0.5, 0.5, 0.5, 0.5),
            (3.494201, 0.1, 1.0, 0.0, 3, 3, True,
             0.163161, 0.480139, 0.494914, 0.810190),
        )
        state = {
            "context": {"clip": object(), "device_param": object()},
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 4.0,
            "time_groups": ((endpoint,), vertical),
            "next_group_index": 0,
            "active_batch": (),
            "batch_settle_polls": 0,
            "group_creation_reversed": {},
            "cleared": False,
            "undo_step_started": False,
            "completed": False,
        }
        harness = Harness()
        harness._perform_exact_automation_full_write(state)

        self.assertEqual([event[0] for event in state["envelope"].events], [4.0])
        self.assertEqual(state["active_batch"], ((endpoint,),))
        self.assertEqual(state["next_group_index"], 1)
        self.assertEqual(len(harness.scheduled), 1)

    def test_equal_time_batch_settles_each_timestamp_inside_one_undo(self):
        class Envelope:
            def __init__(self):
                self.events = []
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events
                    if not start <= event.time <= end
                ]

            def events_in_range(self, start, end):
                return tuple(event for event in self.events if start <= event.time <= end)

        class Harness:
            AUTOMATION_EXACT_EVENT_BATCH_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _verify_exact_automation_full_batch = extracted_method(
                "_verify_exact_automation_full_batch"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )
            _delete_streamed_exact_automation_group = extracted_method(
                "_delete_streamed_exact_automation_group"
            )

            def __init__(self, prepend):
                self.prepend = prepend
                self.scheduled = []
                self.failed = False
                self.performed = False
                self.traces = []

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, raw_value, step):
                controls = type("Controls", (), {
                    "x1": step[7], "y1": step[8],
                    "x2": step[9], "y2": step[10],
                })()
                event = type("Event", (), {
                    # Device envelopes can retain a sub-microbeat offset. The
                    # retry deletion must still remove this exact event group.
                    "time": time_value + (0.0000005 if not self.prepend else 0.0),
                    "value": raw_value,
                    "control_coefficients": controls,
                })()
                if self.prepend:
                    envelope.events.insert(0, event)
                else:
                    envelope.events.append(event)

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_exact_automation_full_write(self, _state):
                self.performed = True

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

            def _automation_trace(self, transaction, stage, details=""):
                self.traces.append((transaction, stage, details))

        ramp_groups = (
            (
                "up",
                (
                    (0.0, 0.1, 1.0, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
                    (0.0, 0.1, 0.0, 0.0, 2, 2, True, 0.55, 0.0, 0.88, 0.32),
                ),
            ),
            (
                "down",
                (
                    (0.0, 0.1, 0.0, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
                    (0.0, 0.1, 1.0, 0.0, 2, 2, True, 0.12, 0.68, 0.45, 1.0),
                ),
            ),
        )
        for label, group in ramp_groups:
            for prepend in (True, False):
                with self.subTest(ramp=label, prepend=prepend):
                    probe_group = tuple(
                        tuple([1.0] + list(step[1:])) for step in group
                    )
                    envelope = Envelope()
                    state = {
                        "stream_id": "ramp",
                        "context": {"device_param": object()},
                        "envelope": envelope,
                        "write_start": 0.0,
                        "write_end": 1.0,
                        # The rightmost edge is probed first. The learned
                        # direction must also be applied to the next edge.
                        "time_groups": (probe_group, group),
                        "active_batch": (probe_group,),
                        "batch_settle_polls": 0,
                        "batch_write_attempts": 1,
                        "group_creation_reversed": {},
                        "next_group_index": 1,
                        "cleared": True,
                        "undo_step_attempted": True,
                        "undo_step_started": True,
                        "completed": False,
                    }
                    harness = Harness(prepend)
                    harness._create_exact_automation_group(state, probe_group)
                    harness._verify_exact_automation_full_batch(state)

                    if prepend:
                        self.assertEqual(envelope.deletes, [])
                        self.assertTrue(state["group_creation_reversed"][1.0])
                    else:
                        # Appending envelopes reject the initial reversed probe;
                        # retry exactly this batch without closing the undo step.
                        self.assertEqual(len(envelope.deletes), 1)
                        self.assertFalse(state["group_creation_reversed"][1.0])
                        self.assertTrue(state["undo_step_started"])
                        self.assertEqual(len(harness.scheduled), 1)
                        harness.scheduled.pop(0)[1]()

                    # A later timestamp is not forced to use this edge's
                    # direction; Live may choose differently for that edge.
                    self.assertNotIn(0.0, state["group_creation_reversed"])

                    self.assertEqual(
                        [event.value for event in envelope.events],
                        [probe_group[0][2], probe_group[1][2]],
                    )
                    self.assertEqual(
                        tuple(
                            getattr(envelope.events[1].control_coefficients, name)
                            for name in ("x1", "y1", "x2", "y2")
                        ),
                        probe_group[1][7:11],
                    )
                    self.assertTrue(harness.performed)
                    self.assertFalse(harness.failed)

    def test_final_committed_mismatch_fails_without_a_second_undo_write(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, time_value, value):
                self.time = time_value
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                # Internal creation order initially matches the authored pair.
                self.events = [Event(1.0, 1.0), Event(1.0, 0.0)]
                self.deletes = []

            def events_in_range(self, start, end):
                selected = [event for event in self.events if start <= event.time <= end]
                # Simulate the Live behavior observed in practice: the later
                # full-range enumeration exposes an equal-time pair opposite
                # to its earlier narrow read.
                return tuple(reversed(selected))

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))

        class Harness:
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_final_event_status = extracted_method(
                "_exact_automation_final_event_status"
            )
            _retry_exact_automation_full_write = extracted_method(
                "_retry_exact_automation_full_write"
            )
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )
            def __init__(self):
                self.scheduled = []
                self.failed = False
                self.performed = False
                self.traces = []

            def _end_undo_step(self, _started):
                pass

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _perform_exact_automation_full_write(self, _state):
                self.performed = True

            def _debug_log(self, _message):
                pass

            def _automation_trace(self, transaction, stage, details=""):
                self.traces.append((transaction, stage, details))

        group = (
            (1.0, 0.1, 1.0, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (1.0, 0.1, 0.0, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
        )
        state = {
            "context": {"device_param": object()},
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 2.0,
            "time_groups": (group,),
            "batch_settle_polls": 0,
            "group_creation_reversed": {},
            "next_group_index": 1,
            "active_batch": (),
            "cleared": True,
            "awaiting_final_audit": True,
            "undo_step_started": False,
            "completed": False,
        }
        harness = Harness()

        status = harness._exact_automation_final_event_status(state)
        self.assertFalse(status["exact"])
        self.assertEqual(status["reason"], "order")
        self.assertEqual(status["reversed_times"], (1.0,))

        original_events = tuple(state["envelope"].events)
        harness._retry_exact_automation_full_write(state, status)
        self.assertEqual(harness.scheduled, [])
        self.assertEqual(tuple(state["envelope"].events), original_events)
        self.assertEqual(state["envelope"].deletes, [])
        self.assertTrue(harness.failed)
        self.assertFalse(harness.performed)

    def test_final_audit_does_not_sample_values_beside_vertical_ramps(self):
        class Controls:
            x1 = 0.163161
            y1 = 0.480139
            x2 = 0.494914
            y2 = 0.810190

        class Event:
            def __init__(self, value):
                self.time = 1.25
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def events_in_range(self, start, end):
                return (Event(20.0), Event(5000.0)) if start <= 1.25 <= end else ()

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_final_event_status = extracted_method(
                "_exact_automation_final_event_status"
            )

            def _parameter_domain_values_from_envelope_events(self, *_arguments):
                raise AssertionError("vertical values must not be sampled")

        controls = (Controls.x1, Controls.y1, Controls.x2, Controls.y2)
        group = (
            (1.25, 0.1, 0.0, 0.0, 1, 1, True) + controls,
            (1.25, 0.1, 1.0, 0.0, 2, 2, True) + controls,
        )
        parameter = type("Parameter", (), {"min": 0.0, "max": 1.0})()
        status = Harness()._exact_automation_final_event_status({
            "context": {"device_param": parameter},
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 2.0,
            "time_groups": (group,),
        })

        self.assertTrue(status["exact"])
        self.assertEqual(status["reason"], "ok")

    def test_persistently_dropped_batch_fails_without_committed_replay(self):
        class Harness:
            AUTOMATION_EXACT_EVENT_BATCH_MAX_SETTLE_POLLS = 2
            AUTOMATION_EXACT_STREAM_MAX_GROUP_ATTEMPTS = 3
            _verify_exact_automation_full_batch = extracted_method(
                "_verify_exact_automation_full_batch"
            )

            def __init__(self):
                self.scheduled = []
                self.performed = False
                self.failed = False

            def _exact_automation_group_status(self, _envelope, _group, *_bounds):
                return "count"

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _perform_exact_automation_full_write(self, _state):
                self.performed = True

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

        group = (
            (1.0, 0.1, 0.5, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
        )
        state = {
            "envelope": object(),
            "write_start": 0.0,
            "write_end": 2.0,
            "active_batch": (group,),
            "batch_settle_polls": 2,
            "batch_write_attempts": 3,
            "group_creation_reversed": {},
            "context": {"device_param": object()},
            "next_group_index": 1,
            "cleared": True,
            "completed": False,
        }
        harness = Harness()
        harness._verify_exact_automation_full_batch(state)

        self.assertEqual(state["next_group_index"], 1)
        self.assertTrue(state["cleared"])
        self.assertEqual(harness.scheduled, [])
        self.assertTrue(harness.failed)
        self.assertFalse(harness.performed)

    def test_final_committed_audit_detects_lost_first_sine_bezier(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        event = type("Event", (), {
            "time": 0.0,
            "value": 0.5,
            "control_coefficients": Controls(),
        })()

        class Envelope:
            def events_in_range(self, start, end):
                return (event,) if start <= event.time <= end else ()

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_final_event_status = extracted_method(
                "_exact_automation_final_event_status"
            )

        sine_out = (
            0.0, 0.0625, 0.5, 0.0, 1, 1, True,
            1.0 / 3.0, math.pi / 6.0, 2.0 / 3.0, 1.0,
        )
        status = Harness()._exact_automation_final_event_status({
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 1.0,
            "time_groups": ((sine_out,),),
        })

        self.assertFalse(status["exact"])
        self.assertEqual(status["reason"], "coefficients")
        self.assertEqual(status["mismatch_groups"], ((sine_out,),))

    def test_delta_final_audit_reads_the_whole_envelope_not_only_patch_ranges(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, time_value):
                self.time = time_value
                self.value = 0.5
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                self.queries = []
                self.events = tuple(Event(value) for value in (0.0, 1.0, 2.0))

            def events_in_range(self, start, end):
                self.queries.append((start, end))
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_final_event_status = extracted_method(
                "_exact_automation_final_event_status"
            )

        steps = tuple(
            (time_value, 0.125, 0.5, 0.0, index, index, True,
             0.5, 0.5, 0.5, 0.5)
            for index, time_value in enumerate((0.0, 1.0, 2.0), start=1)
        )
        envelope = Envelope()
        status = Harness()._exact_automation_final_event_status({
            "envelope": envelope,
            "write_start": 0.0,
            "write_end": 2.0,
            "write_intervals": ((0.99999, 1.00001),),
            "time_groups": ((steps[1],),),
            "audit_time_groups": tuple((step,) for step in reversed(steps)),
        })

        self.assertTrue(status["exact"])
        self.assertEqual(envelope.queries, [(0.0, 2.0000001)])

    def test_first_sine_batch_read_never_queries_a_negative_beat(self):
        class Controls:
            def __init__(self, values):
                self.x1, self.y1, self.x2, self.y2 = values

        class Event:
            def __init__(self, time_value, value, controls):
                self.time = time_value
                self.value = value
                self.control_coefficients = Controls(controls)

        class Envelope:
            def __init__(self):
                self.events = []
                self.queries = []

            def events_in_range(self, start, end):
                self.queries.append((start, end))
                return tuple(event for event in self.events if start <= event.time <= end)

        class Harness:
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

        sine_out = (
            0.0, 0.0625, 0.5, 0.0, 1, 1, True,
            1.0 / 3.0, math.pi / 6.0, 2.0 / 3.0, 1.0,
        )
        envelope = Envelope()
        envelope.events.append(Event(0.0, 0.5, sine_out[7:11]))
        status = Harness()._exact_automation_group_status(
            envelope, (sine_out,), write_start=0.0, write_end=4.0
        )

        self.assertEqual(status, "ok")
        self.assertEqual(len(envelope.queries), 1)
        self.assertEqual(envelope.queries[0][0], 0.0)
        self.assertGreater(envelope.queries[0][1], 0.0)

    def test_device_event_verification_uses_parameter_domain_readback(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        event = type("Event", (), {
            "time": 0.5,
            # Live can expose this in a display/event domain for devices.
            "value": 244.948975,
            "control_coefficients": Controls(),
        })()

        class Envelope:
            def events_in_range(self, start, end):
                return (event,) if start <= event.time <= end else ()

            def value_at_time(self, _time):
                return 0.5

        class Harness:
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

            def _parameter_target_value_from_normalized(self, parameter, normalized):
                return parameter.min + ((parameter.max - parameter.min) * normalized)

        parameter = type("Parameter", (), {"min": 0.0, "max": 1.0})()
        step = (
            0.5, 0.0625, 0.5, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        status = Harness()._exact_automation_group_status(
            Envelope(), (step,), write_start=0.0, write_end=1.0,
            device_param=parameter
        )

        self.assertEqual(status, "ok")

    def test_direct_writer_does_not_sample_values_before_neighbors_exist(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        event = type("Event", (), {
            "time": 0.5,
            # A device event can expose its display-domain value here.
            "value": 244.948975,
            "control_coefficients": Controls(),
        })()

        class Envelope:
            def events_in_range(self, start, end):
                return (event,) if start <= event.time <= end else ()

            def value_at_time(self, _time):
                # Until the left neighbor exists, Live reports a transient
                # value which must not reject an otherwise stored event.
                return 0.0

        class Harness:
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

            def _parameter_target_value_from_normalized(self, parameter, normalized):
                return parameter.min + ((parameter.max - parameter.min) * normalized)

        parameter = type("Parameter", (), {"min": 0.0, "max": 1.0})()
        step = (
            0.5, 0.0625, 0.5, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        harness = Harness()

        self.assertEqual(
            harness._exact_automation_group_status(
                Envelope(), (step,), 0.0, 1.0, parameter, False
            ),
            "ok"
        )
        self.assertEqual(
            harness._exact_automation_group_status(
                Envelope(), (step,), 0.0, 1.0, parameter, True
            ),
            "value"
        )

    def test_phase_point_verification_accepts_live_time_rounding(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        intended_time = 3.494201
        event = type("Event", (), {
            "time": intended_time + 0.000005,
            "value": 0.4,
            "control_coefficients": Controls(),
        })()

        class Envelope:
            def events_in_range(self, start, end):
                return (event,) if start <= event.time <= end else ()

        class Harness:
            AUTOMATION_EXACT_EVENT_TIME_TOLERANCE = 0.00001
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

        step = (
            intended_time, 0.0625, 0.4, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        status = Harness()._exact_automation_group_status(
            Envelope(), (step,), 0.0, 4.0, None, False
        )

        self.assertEqual(status, "ok")

    def test_nearby_microspread_points_are_not_one_same_time_group(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, time_value, value):
                self.time = time_value
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                self.events = (
                    Event(5.0, 0.2),
                    Event(5.00001, 0.8),
                )

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

        class Harness:
            AUTOMATION_EXACT_SAME_TIME_TOLERANCE = 0.000001
            AUTOMATION_EXACT_EVENT_TIME_TOLERANCE = 0.00001
            _exact_automation_group_status = extracted_method(
                "_exact_automation_group_status"
            )

        first = (
            5.0, 0.0625, 0.2, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        second = (
            5.00001, 0.0625, 0.8, 0.0, 2, 2, True,
            0.5, 0.5, 0.5, 0.5,
        )
        harness = Harness()
        envelope = Envelope()

        self.assertEqual(
            harness._exact_automation_group_status(
                envelope, (first,), 0.0, 5.00001, None, False
            ),
            "ok"
        )
        self.assertEqual(
            harness._exact_automation_group_status(
                envelope, (second,), 0.0, 5.00001, None, False
            ),
            "ok"
        )

    def test_final_audit_keeps_ten_microbeat_endpoint_neighbors_distinct(self):
        class Controls:
            x1 = y1 = x2 = y2 = 0.5

        class Event:
            def __init__(self, time_value, value):
                self.time = time_value
                self.value = value
                self.control_coefficients = Controls()

        class Envelope:
            def __init__(self):
                self.events = (
                    Event(5.0, 0.2),
                    Event(5.00001, 0.8),
                )

            def events_in_range(self, start, end):
                return tuple(
                    event for event in self.events
                    if start <= event.time <= end
                )

        class Harness:
            AUTOMATION_EXACT_SAME_TIME_TOLERANCE = 0.000001
            AUTOMATION_EXACT_EVENT_TIME_TOLERANCE = 0.00001
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_final_event_status = extracted_method(
                "_exact_automation_final_event_status"
            )

        first = (
            5.0, 0.0625, 0.2, 0.0, 1, 1, True,
            0.5, 0.5, 0.5, 0.5,
        )
        second = (
            5.00001, 0.0625, 0.8, 0.0, 2, 2, True,
            0.5, 0.5, 0.5, 0.5,
        )
        status = Harness()._exact_automation_final_event_status({
            "envelope": Envelope(),
            "write_start": 0.0,
            "write_end": 5.00001,
            "time_groups": ((second,), (first,)),
        })

        self.assertTrue(status["exact"])
        self.assertEqual(status["reason"], "ok")

    def test_final_full_range_audit_never_acknowledges_exhausted_mismatch(self):
        class Harness:
            _retry_exact_automation_full_write = extracted_method(
                "_retry_exact_automation_full_write"
            )

            def __init__(self):
                self.failed = False

            def _fail_exact_automation_full_write(self, _state):
                self.failed = True

            def _debug_log(self, _message):
                pass

            def _automation_trace(self, *_args):
                pass

        state = {"completed": False}
        harness = Harness()
        harness._retry_exact_automation_full_write(
            state,
            {
                "exact": False,
                "structural": True,
                "mismatch_groups": (),
                "reversed_times": (),
                "reason": "missing",
            }
        )

        self.assertTrue(harness.failed)

    def test_incremental_pencil_points_share_one_idempotently_closed_undo_step(self):
        class Harness:
            _append_automation_pencil_point = extracted_method(
                "_append_automation_pencil_point"
            )
            _finalize_automation_pencil_stroke = extracted_method(
                "_finalize_automation_pencil_stroke"
            )
            _fail_automation_pencil_stroke = extracted_method(
                "_fail_automation_pencil_stroke"
            )

            def __init__(self):
                self.begin_count = 0
                self.end_count = 0
                self.writes = []
                self._automation_pencil_stroke = {
                    "stroke_id": 7,
                    "control_index": 2,
                    "clip": object(),
                    "device_param": object(),
                    "loop_start": 0.0,
                    "loop_end": 4.0,
                    "point_duration": 0.125,
                    "logical_steps": (),
                    "had_authored_steps": False,
                    "last_point": None,
                    "next_sequence": 1,
                    "entries": [],
                    "failed": False,
                    "undo_step_attempted": False,
                    "undo_step_started": False,
                    "last_activity": time.monotonic(),
                }

            def _begin_undo_step(self):
                self.begin_count += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_count += 1

            def _write_incremental_automation_pencil_interval(self, _state, previous, point):
                self.writes.append((previous, point))
                return True

            def _merge_incremental_automation_pencil_point(self, steps, _previous, point):
                return tuple(steps) + (point,)

            def _store_authored_automation_steps(self, *_args):
                pass

            def _automation_write_error_response(self, *_args, **_kwargs):
                raise AssertionError("unexpected pencil failure")

        harness = Harness()
        harness._append_automation_pencil_point(7, ["P", "P", "7", "1:1.000000:0.250000:11:1"])
        harness._append_automation_pencil_point(7, ["P", "P", "7", "2:1.125000:0.750000:12:2"])
        self.assertEqual(harness.begin_count, 1)
        self.assertEqual(len(harness.writes), 2)

        state = harness._automation_pencil_stroke
        harness._finalize_automation_pencil_stroke(state)
        harness._finalize_automation_pencil_stroke(state)
        self.assertEqual(harness.end_count, 1)

    def test_malformed_first_pencil_point_never_opens_an_undo_step(self):
        class Harness:
            _append_automation_pencil_point = extracted_method(
                "_append_automation_pencil_point"
            )
            _finalize_automation_pencil_stroke = extracted_method(
                "_finalize_automation_pencil_stroke"
            )
            _fail_automation_pencil_stroke = extracted_method(
                "_fail_automation_pencil_stroke"
            )

            def __init__(self):
                self.begin_count = 0
                self.end_count = 0
                self.errors = 0
                self._automation_pencil_stroke = {
                    "stroke_id": 8,
                    "control_index": 0,
                    "failed": False,
                    "undo_step_attempted": False,
                    "undo_step_started": False,
                }

            def _begin_undo_step(self):
                self.begin_count += 1
                return True

            def _end_undo_step(self, _started):
                self.end_count += 1

            def _automation_write_error_response(self, *_args, **_kwargs):
                self.errors += 1

        harness = Harness()
        harness._append_automation_pencil_point(8, ["P", "P", "8", "malformed"])
        self.assertEqual(harness.begin_count, 0)
        self.assertEqual(harness.end_count, 0)
        self.assertEqual(harness.errors, 1)
        self.assertIsNone(harness._automation_pencil_stroke)

    def test_pencil_timeout_closes_an_open_group_once(self):
        class Harness:
            AUTOMATION_PENCIL_INACTIVITY_TIMEOUT = 8.0
            _expire_automation_pencil_stroke = extracted_method(
                "_expire_automation_pencil_stroke"
            )
            _finalize_automation_pencil_stroke = extracted_method(
                "_finalize_automation_pencil_stroke"
            )

            def __init__(self):
                self.end_count = 0
                self._automation_pencil_stroke = {
                    "undo_step_started": True,
                    "last_activity": 10.0,
                }

            def _end_undo_step(self, started):
                if started:
                    self.end_count += 1

        harness = Harness()
        harness._expire_automation_pencil_stroke(now=19.0)
        harness._expire_automation_pencil_stroke(now=20.0)
        self.assertEqual(harness.end_count, 1)

    def test_malformed_active_pencil_packet_closes_the_open_group(self):
        class Harness:
            _append_automation_pencil_point = extracted_method(
                "_append_automation_pencil_point"
            )
            _finalize_automation_pencil_stroke = extracted_method(
                "_finalize_automation_pencil_stroke"
            )
            _fail_automation_pencil_stroke = extracted_method(
                "_fail_automation_pencil_stroke"
            )

            def __init__(self):
                self.end_count = 0
                self.error_count = 0
                self._automation_pencil_stroke = {
                    "stroke_id": 9,
                    "control_index": 1,
                    "failed": False,
                    "undo_step_started": True,
                }

            def _end_undo_step(self, started):
                if started:
                    self.end_count += 1

            def _automation_write_error_response(self, *_args, **_kwargs):
                self.error_count += 1

        harness = Harness()
        harness._append_automation_pencil_point(9, ["P", "P", "9"])
        self.assertEqual(harness.error_count, 1)
        self.assertEqual(harness.end_count, 1)
        self.assertIsNone(harness._automation_pencil_stroke)

    def test_empty_pencil_stroke_finalizes_without_an_undo_group(self):
        class Harness:
            _finalize_automation_pencil_stroke = extracted_method(
                "_finalize_automation_pencil_stroke"
            )

            def __init__(self):
                self.end_count = 0
                self._automation_pencil_stroke = {
                    "undo_step_started": False,
                }

            def _end_undo_step(self, _started):
                self.end_count += 1

        harness = Harness()
        harness._finalize_automation_pencil_stroke()
        self.assertEqual(harness.end_count, 0)
        self.assertIsNone(harness._automation_pencil_stroke)

    def test_exact_delta_reconstructs_the_changed_event_and_local_neighbourhood(self):
        class Harness:
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_sort_key = extracted_method("_automation_sort_key")
            _automation_sorted_steps = extracted_method("_automation_sorted_steps")
            _automation_step_from_entry = extracted_method("_automation_step_from_entry")
            _reconstruct_exact_automation_delta = extracted_method(
                "_reconstruct_exact_automation_delta"
            )

        baseline = tuple(
            (float(index), 0.125, index / 100.0, 0.0, 0, index + 1, True, 0.5, 0.5, 0.5, 0.5)
            for index in range(100)
        )
        replacement = "50.000000:0.125000:0.900000:0.000000:55:51:1:0.200000000:0.800000000:0.700000000:0.900000000"
        reconstructed = Harness()._reconstruct_exact_automation_delta(
            baseline,
            ["R:50:50:" + replacement],
            (0.0, 99.0)
        )
        self.assertIsNotNone(reconstructed)
        final_steps, intervals = reconstructed
        self.assertEqual(len(final_steps), 100)
        self.assertEqual(final_steps[50][2], 0.9)
        self.assertEqual(intervals, ((49.0, 51.0),))
        self.assertEqual(final_steps[0][7:], baseline[0][7:])
        self.assertEqual(final_steps[99][7:], baseline[99][7:])

    def test_exact_delta_preserves_an_insert_beyond_the_current_domain_end(self):
        class Harness:
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_sort_key = extracted_method("_automation_sort_key")
            _automation_sorted_steps = extracted_method("_automation_sorted_steps")
            _automation_step_from_entry = extracted_method("_automation_step_from_entry")
            _reconstruct_exact_automation_delta = extracted_method(
                "_reconstruct_exact_automation_delta"
            )

        baseline = (
            (0.0, 0.125, 0.2, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (1.0, 0.125, 0.8, 0.0, 2, 2, True, 0.2, 0.8, 0.7, 0.9),
        )
        inserted = (
            "2.000000:0.125000:0.600000:0.000000:3:3:1:"
            "0.100000000:0.700000000:0.800000000:0.900000000"
        )

        final_steps, intervals = Harness()._reconstruct_exact_automation_delta(
            baseline, ["I:2:" + inserted], (0.0, 1.0)
        )

        self.assertEqual([step[0] for step in final_steps], [0.0, 1.0, 2.0])
        self.assertEqual(final_steps[-1][7:], (0.1, 0.7, 0.8, 0.9))
        self.assertEqual(intervals, ((1.0, 2.0),))

    def test_exact_delta_micro_spreads_affected_verticals_without_losing_controls(self):
        class Harness:
            AUTOMATION_EXACT_VERTICAL_TIME_SPACING = 0.00002
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_sort_key = extracted_method("_automation_sort_key")
            _automation_sorted_steps = extracted_method("_automation_sorted_steps")
            _spread_exact_automation_verticals = extracted_method(
                "_spread_exact_automation_verticals"
            )

        linear = (0.5, 0.5, 0.5, 0.5)
        curved = (0.171368, 0.461610, 0.503336, 0.792348)
        steps = (
            (0.0, 0.125, 0.28, 0.0, 1, 1, True, *linear),
            (0.0, 0.125, 0.78, 0.0, 2, 2, True, *curved),
            (1.333333, 0.125, 0.28, 0.0, 3, 3, True, *linear),
            (1.333333, 0.125, 0.78, 0.0, 4, 4, True, *curved),
            (2.0, 0.125, 0.4, 0.0, 5, 5, True, *linear),
        )

        spread, intervals, group_count, maximum_offset = (
            Harness()._spread_exact_automation_verticals(
                steps, ((0.0, 2.0),)
            )
        )

        self.assertEqual(intervals, ((0.0, 2.0),))
        self.assertEqual(group_count, 2)
        self.assertAlmostEqual(maximum_offset, 0.00002)
        self.assertEqual([step[4] for step in spread], [1, 2, 3, 4, 5])
        self.assertEqual(
            [round(step[0], 6) for step in spread],
            [0.0, 0.00002, 1.333313, 1.333333, 2.0]
        )
        self.assertEqual(spread[1][7:], curved)
        self.assertEqual(spread[3][7:], curved)
        self.assertTrue(all(
            float(right[0]) - float(left[0]) > 0.000001
            for left, right in zip(spread, spread[1:])
        ))

        second_only, _intervals, second_count, _offset = (
            Harness()._spread_exact_automation_verticals(
                steps, ((1.0, 2.0),)
            )
        )
        self.assertEqual(second_count, 1)
        self.assertEqual(second_only[0][0], 0.0)
        self.assertEqual(second_only[1][0], 0.0)
        self.assertAlmostEqual(second_only[2][0], 1.333313)
        self.assertAlmostEqual(second_only[3][0], 1.333333)

    def test_exact_delta_extends_left_only_across_curves_live_can_reset(self):
        class Harness:
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_sort_key = extracted_method("_automation_sort_key")
            _automation_sorted_steps = extracted_method("_automation_sorted_steps")
            _automation_step_from_entry = extracted_method("_automation_step_from_entry")
            _reconstruct_exact_automation_delta = extracted_method(
                "_reconstruct_exact_automation_delta"
            )

        linear = (0.5, 0.5, 0.5, 0.5)
        curved = (0.1, 0.8, 0.7, 0.9)
        baseline = tuple(
            (time_value, 0.125, 0.2, 0.0, time_value + 1, time_value + 1,
             True, *(curved if time_value == 1 else linear))
            for time_value in range(3)
        )
        insertion = (
            "3.000000:0.125000:0.700000:0.000000:4:4:1:"
            "0.500000000:0.500000000:0.500000000:0.500000000"
        )

        final_steps, intervals = Harness()._reconstruct_exact_automation_delta(
            baseline,
            ["I:3:" + insertion],
            (0.0, 4.0)
        )

        self.assertEqual(len(final_steps), 4)
        self.assertEqual(intervals, ((1.0, 3.0),))

        chained_baseline = tuple(
            tuple(list(step[:7]) + list(curved if step[0] == 0 else step[7:]))
            for step in baseline
        )
        _final_steps, chained_intervals = Harness()._reconstruct_exact_automation_delta(
            chained_baseline,
            ["I:3:" + insertion],
            (0.0, 4.0)
        )
        self.assertEqual(chained_intervals, ((0.0, 3.0),))

        deletion_baseline = tuple(
            (time_value, 0.125, 0.2, 0.0, time_value + 1, time_value + 1,
             True, *(curved if time_value == 1 else linear))
            for time_value in range(5)
        )
        _final_steps, deletion_intervals = Harness()._reconstruct_exact_automation_delta(
            deletion_baseline,
            ["D:3"],
            (0.0, 4.0)
        )
        self.assertEqual(deletion_intervals, ((1.0, 4.0),))

    def test_exact_delta_deleting_last_event_reports_an_empty_envelope(self):
        class Harness:
            _send_exact_automation_delta_response = extracted_method(
                "_send_exact_automation_delta_response"
            )

            def __init__(self):
                self.response = None

            def _parameter_normalized_value(self, _parameter):
                return 0.4

            def _automation_response_fields(self, *_args, **_kwargs):
                return ["0", "0.000000", "0.000000", "5", "patch", "1"]

            def _send_sys_ex_message(self, response, manufacturer):
                self.response = (response, manufacturer)

        context = {
            "control_index": 0,
            "device_param": object(),
            "clip": object(),
            "domain": (0.0, 4.0),
        }
        harness = Harness()
        harness._send_exact_automation_delta_response(
            context, object(), (), "REV", ((1.0, 1.0),), "5"
        )
        self.assertTrue(harness.response[0].startswith("0|0|0.400000|"))
        self.assertEqual(harness.response[1], 0x31)

    def test_exact_delta_rewrites_the_complete_dependency_interval(self):
        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.created = []
                self.writes = []
                self.begin_count = 0
                self.end_count = 0
                self.reenable_count = 0

            def _begin_undo_step(self):
                self.begin_count += 1
                return True

            def _end_undo_step(self, started):
                if started:
                    self.end_count += 1

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: step[0]))

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, raw_value, step):
                self.created.append((time_value, raw_value, step[4]))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((
                    start, end, tuple(steps), allow_empty, endpoint_padding
                ))
                return True

            def _restore_written_automation(self, _parameter, before):
                self.assert_undo_is_open = self.begin_count > self.end_count
                self.reenable_count += 1

            def _debug_log(self, message):
                raise AssertionError(message)

        baseline = (
            (0.0, 0.125, 0.2, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (1.0, 0.125, 0.8, 0.0, 2, 2, True, 0.1, 0.8, 0.7, 0.9),
        )
        inserted = (2.0, 0.125, 0.6, 0.0, 3, 3, True, 0.5, 0.5, 0.5, 0.5)
        harness = Harness()

        applied = harness._apply_exact_automation_delta(
            {"device_param": object()},
            object(),
            baseline + (inserted,),
            ((1.0, 2.0),),
            automation_before=(1, False)
        )

        self.assertTrue(applied)
        self.assertEqual(harness.created, [])
        self.assertEqual(harness.writes[0][0:2], (1.0, 2.0))
        self.assertEqual(harness.writes[0][2], (baseline[1], inserted))
        self.assertTrue(harness.writes[0][3])
        self.assertEqual(harness.writes[0][4], 0.0000001)
        self.assertEqual(harness.begin_count, 1)
        self.assertEqual(harness.end_count, 1)
        self.assertEqual(harness.reenable_count, 1)
        self.assertTrue(harness.assert_undo_is_open)

    def test_exact_delta_extends_only_the_end_marker_before_writing(self):
        class Clip:
            def __init__(self):
                self._end_marker = 1.0
                self.loop_end = 1.0

            @property
            def end_marker(self):
                return self._end_marker

            @end_marker.setter
            def end_marker(self, value):
                self._end_marker = float(value)
                # Simulate a host that couples the markers so the writer's
                # loop-preservation guard is exercised as well.
                self.loop_end = float(value)

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self, clip):
                self.clip = clip
                self.created = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, value, _step):
                self.created.append((
                    time_value, value, self.clip.end_marker, self.clip.loop_end
                ))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, _start, _end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.created.append((
                    len(tuple(steps)), allow_empty,
                    self.clip.end_marker, self.clip.loop_end,
                    endpoint_padding,
                ))
                return True

            def _debug_log(self, message):
                raise AssertionError(message)

        baseline = (
            (0.0, 0.125, 0.2, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (1.0, 0.125, 0.8, 0.0, 2, 2, True, 0.2, 0.8, 0.7, 0.9),
        )
        inserted = (2.0, 0.125, 0.6, 0.0, 3, 3, True, 0.1, 0.7, 0.8, 0.9)
        clip = Clip()
        harness = Harness(clip)

        applied = harness._apply_exact_automation_delta(
            {"clip": clip, "device_param": object()},
            object(), baseline + (inserted,), ((1.0, 2.0),),
            required_domain_end=2.0
        )

        self.assertTrue(applied)
        self.assertEqual(clip.end_marker, 2.0)
        self.assertEqual(clip.loop_end, 1.0)
        self.assertEqual(
            harness.created,
            [(2, True, 2.0, 1.0, 0.0000001)]
        )

    def test_exact_delta_delete_rewrites_the_supplied_dependency_range(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.writes = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((
                    start, end, tuple(steps), allow_empty, endpoint_padding
                ))
                return True

            def _debug_log(self, message):
                raise AssertionError(message)

        baseline = tuple(
            (float(index), 0.125, 0.2, 0.0, index + 1, index + 1,
             True, 0.5, 0.5, 0.5, 0.5)
            for index in range(5)
        )
        envelope = Envelope()

        harness = Harness()
        applied = harness._apply_exact_automation_delta(
            {"device_param": object()},
            envelope,
            baseline[:3] + baseline[4:],
            ((2.0, 4.0),)
        )

        self.assertTrue(applied)
        self.assertEqual(envelope.deleted, [])
        self.assertEqual(harness.writes[0][0:2], (2.0, 4.0))
        self.assertEqual(
            [step[0] for step in harness.writes[0][2]],
            [2.0, 4.0]
        )

    def test_exact_delta_rebuilds_only_the_touched_vertical_group(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.created = []
                self.writes = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, value, step):
                self.created.append((time_value, value, step[4]))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((start, end, tuple(steps)))
                return True

            def _debug_log(self, message):
                raise AssertionError(message)

        baseline = (
            (1.0, 0.125, 0.2, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5),
            (1.0, 0.125, 0.8, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
        )
        envelope = Envelope()
        harness = Harness()
        self.assertTrue(
            harness._apply_exact_automation_delta(
                {"device_param": object()}, envelope,
                baseline[1:], ((1.0, 1.0),)
            )
        )
        self.assertEqual(envelope.deleted, [])
        self.assertEqual(harness.created, [])
        self.assertEqual(harness.writes, [(1.0, 1.0, (baseline[1],))])

    def test_exact_delta_move_rewrites_the_full_curved_dependency_chain(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.created = []
                self.writes = []
                self.traces = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, value, step):
                self.created.append((time_value, value, step[4]))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((start, end, tuple(steps)))
                return True

            def _automation_trace(self, token, stage, details):
                self.traces.append((token, stage, details))

            def _debug_log(self, message):
                raise AssertionError(message)

        baseline = (
            (0.0, 0.125, 0.2, 0.0, 1, 1, True, 0.1, 0.2, 0.8, 0.9),
            (1.0, 0.125, 0.5, 0.0, 2, 2, True, 0.2, 0.3, 0.7, 0.8),
            (3.0, 0.125, 0.8, 0.0, 3, 3, True, 0.3, 0.4, 0.6, 0.7),
        )
        moved = tuple(list(baseline[1][:1]) + list(baseline[1][1:]))
        moved = tuple([2.0] + list(moved[1:]))
        final_steps = (baseline[0], moved, baseline[2])
        envelope = Envelope()
        harness = Harness()

        self.assertTrue(
            harness._apply_exact_automation_delta(
                {"device_param": object()}, envelope, final_steps,
                ((0.0, 3.0),), trace_token="move-1"
            )
        )
        self.assertEqual(envelope.deleted, [])
        self.assertEqual(harness.created, [])
        self.assertEqual(harness.writes, [(0.0, 3.0, final_steps)])
        self.assertEqual(harness.traces[0][0:2], (
            "move-1", "delta_range_write"
        ))
        self.assertIn(
            "ranges=1 events=3 passes=1 reversed_groups=0 elapsed_ms=",
            harness.traces[0][2]
        )

    def _settled_delta_fixture(self, song):
        class Event:
            def __init__(self, time_value, value):
                self.time = time_value
                self.value = value

        class Envelope:
            def __init__(self, points):
                self.events = [Event(t, v) for t, v in points]
                self.deletes = []

            def delete_events_in_range(self, start, end):
                self.deletes.append((start, end))
                self.events = [
                    event for event in self.events if not start <= event.time < end
                ]

            def events_in_range(self, start, end):
                raise AssertionError("single-pass edits do not probe Live")

        class Harness(AutomationRestoreSupport):
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            AUTOMATION_EXACT_VERTICAL_TIME_SPACING = 0.00002
            _exact_delta_write_intervals = extracted_method(
                "_exact_delta_write_intervals"
            )
            _automation_step_from_entry = extracted_method("_automation_step_from_entry")
            _automation_step_tuple = extracted_method("_automation_step_tuple")
            _automation_step_id = extracted_method("_automation_step_id")
            _automation_step_order = extracted_method("_automation_step_order")
            _reconstruct_exact_automation_delta = extracted_method(
                "_reconstruct_exact_automation_delta"
            )
            _spread_exact_automation_verticals = extracted_method(
                "_spread_exact_automation_verticals"
            )
            _start_settled_exact_automation_delta = extracted_method(
                "_start_settled_exact_automation_delta"
            )
            _clear_settled_exact_automation_delta_ranges = extracted_method(
                "_clear_settled_exact_automation_delta_ranges"
            )
            _write_settled_exact_automation_delta_ranges = extracted_method(
                "_write_settled_exact_automation_delta_ranges"
            )
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _exact_automation_time_groups = extracted_method(
                "_exact_automation_time_groups"
            )
            _create_exact_automation_group = extracted_method(
                "_create_exact_automation_group"
            )

            def __init__(self):
                self.scheduled = []
                self.created = []
                self.traces = []
                self.undo_begins = 0
                self.undo_ends = 0
                self.events = []

            def _begin_undo_step(self):
                self.undo_begins += 1
                return True

            def _end_undo_step(self, started):
                self.undo_ends += int(bool(started))
                self.events.append("undo-end")

            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )

            def song(self):
                return song

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, envelope, time_value, value, step):
                self.created.append((time_value, value, step[5]))
                envelope.events.append(Event(time_value, value))

            def _automation_trace(self, transaction, stage, details=""):
                self.traces.append((transaction, stage, details))

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _debug_log(self, message):
                raise AssertionError(message)

        return Harness, Envelope

    def test_active_linear_delta_retains_an_endpoint_until_creation(self):
        song = type("Song", (), {"re_enable_automation_enabled": False})()
        Harness, Envelope = self._settled_delta_fixture(song)
        parameter = type("Parameter", (), {"automation_state": 1})()

        # Filter Drive tx 131, the middle of three, and a left-endpoint move.
        for points, moved, new_time, retained in (
                (((0.3125, 0.348652005196), (0.875, 0.438113013903)), 1, 1.125, 0),
                (((0.9999, 0.4), (1.0, 0.4), (1.0001, 0.4)), 1, 1.0, 2),
                (((0.25, 0.4), (1.0, 0.4)), 0, 0.625, 1)):
            with self.subTest(points=points):
                harness, envelope = Harness(), Envelope(points)
                baseline = tuple(
                    (t, 0.125, v, 0.0, i, i + 1, True, 0.5, 0.5, 0.5, 0.5)
                    for i, (t, v) in enumerate(points)
                )
                replacement = "R:{0}:{0}:{1}:0.125:0.131127:0:{0}:{2}:1:0.5:0.5:0.5:0.5"
                steps, ranges = harness._reconstruct_exact_automation_delta(
                    baseline, [replacement.format(moved, new_time, moved + 1)], (0.0, 4.0)
                )
                steps, ranges, _, _ = harness._spread_exact_automation_verticals(steps, ranges)
                endpoint = envelope.events[retained]
                state = harness._start_settled_exact_automation_delta(
                    {"clip": object(), "device_param": parameter, "snapshot": baseline},
                    envelope, steps, ranges, harness._automation_write_state(parameter),
                    single_point_edit=True
                )
                self.assertEqual(len(envelope.deletes), 1)
                self.assertEqual(envelope.events, [endpoint])
                self.assertEqual([ticks for ticks, _ in harness.scheduled], [1])
                harness.scheduled.pop()[1]()
                self.assertEqual(harness.events, ["undo-end"])
                self.assertEqual(
                    harness.created,
                    [(step[0], step[2], step[5]) for step in reversed(steps)
                     if step[0] != endpoint.time]
                )
                self.assertEqual(
                    sorted((item.time, item.value) for item in envelope.events),
                    [(step[0], step[2]) for step in steps]
                )
                self.assertEqual(state["intervals"], ranges)
                self.assertEqual([ticks for ticks, _ in harness.scheduled], [2])

                for before, single in (
                        ((2, True), True), ((0, False), True), ((1, False), False)):
                    harness, envelope = Harness(), Envelope(points)
                    state = harness._start_settled_exact_automation_delta(
                        {"clip": object(), "device_param": parameter, "snapshot": baseline},
                        envelope, steps, ranges, before, single_point_edit=single
                    )
                    self.assertEqual(state["write_intervals"], ranges)
                    self.assertEqual(envelope.events, [])
                    harness.scheduled.pop()[1]()

    def test_linear_insert_keeps_existing_points_on_the_playing_envelope(self):
        song = type("Song", (), {"re_enable_automation_enabled": False})()
        Harness, Envelope = self._settled_delta_fixture(song)

        class InsertHarness(Harness):
            _handle_exact_automation_delta = extracted_method("_handle_exact_automation_delta")
            _automation_payload_checksum = extracted_method("_automation_payload_checksum")

            def _resolve_automation_context(self, *_args):
                return context, envelope, context["snapshot"], "OLD", "ok"

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _finalize_exact_automation_delta(self, state):
                self.audit_ranges = state["intervals"]

        # Tone Sculpt 2 tx 175/176 and the reversed order of the first taps.
        for times, position, inserted in (
                ((18.0,), 1, 32.0), ((18.0, 32.0), 1, 26.0), ((32.0,), 0, 18.0)):
            with self.subTest(times=times, inserted=inserted):
                value = 0.692913025383
                envelope = Envelope([(t, value) for t in times])
                originals = tuple(envelope.events)
                context = {
                    "domain": (0.0, 64.0),
                    "clip": object(),
                    "device_param": type("Parameter", (), {"automation_state": 1})(),
                    "snapshot": tuple(
                        (t, 0.125, value, 0.0, 0, i + 1, True, 0.5, 0.5, 0.5, 0.5)
                        for i, t in enumerate(times)
                    ),
                }
                harness = InsertHarness()
                entry = "I:{}:{}:0.125:0.692913:0:42:{}:1:0.5:0.5:0.5:0.5".format(
                    position, inserted, position + 1
                )
                fields = ["D", "3", "CTX", "OLD", "0.125", entry]
                checksum = harness._automation_payload_checksum("|".join(fields))
                harness._handle_exact_automation_delta(
                    fields + ["1", "{:08X}".format(checksum), "176"]
                )
                self.assertEqual(tuple(envelope.events), originals)
                self.assertEqual(len(envelope.deletes), 1)
                self.assertEqual(harness.created, [])
                self.assertEqual([t for t, _ in harness.scheduled], [1])
                harness.scheduled.pop()[1]()
                self.assertEqual(harness.created, [(inserted, 0.692913, position + 1)])
                self.assertEqual(harness.events, ["undo-end"])
                self.assertEqual([t for t, _ in harness.scheduled], [2])
                harness.scheduled.pop()[1]()
                self.assertEqual(harness.audit_ranges, ((18.0, 32.0),))
                self.assertEqual(harness.scheduled, [])

    def test_exact_delta_keeps_full_write_for_dependent_or_structural_edits(self):
        class Harness:
            AUTOMATION_EXACT_VERTICAL_TIME_SPACING = 0.00002
            _exact_delta_write_intervals = extracted_method("_exact_delta_write_intervals")

        first = (1.0, 0.125, 0.2, 0.0, 1, 1, True, 0.5, 0.5, 0.5, 0.5)
        last = (2.0, 0.125, 0.2, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5)
        moved = (1.5,) + last[1:]
        curved = first[:-4] + (0.2, 0.3, 0.5, 0.8)
        full = ((1.0, 2.0),)
        for old, new, ranges in (
                ((first,), (moved,), full),
                ((first, last), (first,), full),
                ((first, last), (first, last, last), full),
                ((first, last), (first, (1.00002,) + moved[1:], last), full),
                ((first, last), (first, moved[:-4] + curved[-4:], last), full),
                ((first, last), (first, moved, last[:2] + (0.9,) + last[3:]), full),
                ((curved, last), (curved, moved), full),
                ((first, last), (first, moved[:-4] + curved[-4:]), full),
                ((first, last), (first, (1.00002,) + moved[1:]), full),
                ((first, last), (first, moved), ((1.5, 2.0),)),
                ((first, last), (first, moved), ((1.0, 1.5), (1.9, 2.0))),
                ((first, last), ((1.1,) + first[1:], moved), full)):
            self.assertEqual(Harness()._exact_delta_write_intervals(old, new, ranges), ranges)

    def test_exact_delta_uses_one_wait_and_one_write_for_duplicate_seam(self):
        curved = (0.12, 0.68, 0.45, 1.0)
        steps = (
            (1.0, 0.125, 0.7, 0.0, 1, 1, True, *curved),
            (2.0, 0.125, 0.7, 0.0, 2, 2, True, 0.5, 0.5, 0.5, 0.5),
            (2.0, 0.125, 0.2, 0.0, 3, 3, True, *curved),
            (3.0, 0.125, 0.7, 0.0, 4, 4, True, 0.5, 0.5, 0.5, 0.5),
        )
        song = type("Song", (), {"re_enable_automation_enabled": False})()
        Harness, Envelope = self._settled_delta_fixture(song)
        harness, envelope = Harness(), Envelope([(1.0, 0.2), (2.0, 0.3)])

        class Parameter:
            automation_state = 1

            def re_enable_automation(self):
                harness.events.append("re-enable")

        parameter = Parameter()
        state = harness._start_settled_exact_automation_delta(
            {"clip": object(), "device_param": parameter},
            envelope,
            steps,
            ((1.0, 3.0),),
            automation_before=harness._automation_write_state(parameter),
            trace_token="duplicate-1"
        )

        self.assertIsNotNone(state)
        self.assertEqual(harness.created, [])
        self.assertEqual(harness.undo_begins, 1)
        self.assertEqual(harness.undo_ends, 0)
        self.assertEqual(harness.scheduled[0][0], 1)

        # Between clear and create the button lights, even though the
        # parameter already reports active at the end of creation.
        song.re_enable_automation_enabled = True
        harness.scheduled.pop(0)[1]()

        self.assertEqual(
            harness.created,
            [(3.0, 0.7, 4), (2.0, 0.7, 2),
             (2.0, 0.2, 3), (1.0, 0.7, 1)]
        )
        self.assertEqual(len(envelope.deletes), 1)
        self.assertEqual(harness.scheduled[0][0], 2)
        self.assertEqual(harness.undo_ends, 1)
        self.assertEqual(harness.events, ["re-enable", "undo-end"])
        self.assertFalse(state["group_creation_reversed"][2.0])
        self.assertTrue(all(
            not reversed_group
            for reversed_group in state["group_creation_reversed"].values()
        ))
        self.assertTrue(any(
            stage == "delta_single_pass" and "correction_writes=0" in details
            for _token, stage, details in harness.traces
        ))

    def test_exact_delta_adjacent_replacements_use_one_merged_range(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.created = []
                self.writes = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, value, step):
                self.created.append((time_value, value, step[4]))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((start, end, tuple(steps)))
                return True

            def _debug_log(self, message):
                raise AssertionError(message)

        curved = (0.1, 0.8, 0.7, 0.9)
        baseline = tuple(
            (float(index), 0.125, 0.2 + index * 0.1, 0.0,
             index + 1, index + 1, True, *curved)
            for index in range(5)
        )
        final_steps = tuple(
            tuple(list(step[:2]) + [step[2] * 0.5] + list(step[3:]))
            if index in (2, 3) else step
            for index, step in enumerate(baseline)
        )
        harness = Harness()

        self.assertTrue(harness._apply_exact_automation_delta(
            {"device_param": object()}, Envelope(), final_steps,
            ((0.0, 4.0),)
        ))

        self.assertEqual(harness.created, [])
        self.assertEqual(harness.writes, [(0.0, 4.0, final_steps)])

    def test_exact_delta_range_keeps_a_vertical_predecessor_atomic(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _apply_exact_automation_delta = extracted_method(
                "_apply_exact_automation_delta"
            )

            def __init__(self):
                self.created = []
                self.writes = []
                self.traces = []

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _parameter_target_value_from_normalized(self, _parameter, value):
                return value

            def _create_automation_event(self, _envelope, time_value, value, step):
                self.created.append((time_value, value, step[4]))

            def _write_exact_automation_events_to_envelope(
                    self, _envelope, _parameter, start, end, steps,
                    allow_empty=False, endpoint_padding=0.0001):
                self.writes.append((start, end, tuple(steps)))
                return True

            def _automation_trace(self, token, stage, details):
                self.traces.append((token, stage, details))

            def _debug_log(self, message):
                raise AssertionError(message)

        curved = (0.1, 0.8, 0.7, 0.9)
        baseline = (
            (0.0, 0.125, 0.2, 0.0, 1, 1, True, *curved),
            (0.0, 0.125, 0.4, 0.0, 2, 2, True, *curved),
            (1.0, 0.125, 0.8, 0.0, 3, 3, True, *curved),
        )
        moved = tuple([1.5] + list(baseline[2][1:]))
        harness = Harness()

        final_steps = baseline[:2] + (moved,)
        self.assertTrue(harness._apply_exact_automation_delta(
            {"device_param": object()}, Envelope(), final_steps,
            ((0.0, 1.5),),
            trace_token="vertical-1"
        ))

        self.assertEqual(harness.created, [])
        self.assertEqual(harness.writes, [(0.0, 1.5, final_steps)])
        self.assertEqual(harness.traces[0][0:2], (
            "vertical-1", "delta_range_write"
        ))

    def test_exact_delta_acceptance_rereads_only_the_changed_range(self):
        class Harness:
            _accepted_exact_automation_delta_snapshot = extracted_method(
                "_accepted_exact_automation_delta_snapshot"
            )
            _automation_steps_preserving_unchanged_vertical_values = extracted_method(
                "_automation_steps_preserving_unchanged_vertical_values"
            )

            def __init__(self):
                self.reads = []

            def _automation_steps_from_envelope_events(
                    self, _envelope, _parameter, start, length, _duration):
                self.reads.append((start, length))
                return tuple(
                    (time_value, 0.125, 0.75, 0.0, 0, index + 1,
                     True, 0.5, 0.5, 0.5, 0.5)
                    for index, time_value in enumerate((149.0, 150.0, 151.0))
                )

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _automation_step_tuple(self, step, _index=0):
                return tuple(step)

        intended = tuple(
            (float(index), 0.125, 0.5, 0.0, 0, index + 1,
             True, 0.5, 0.5, 0.5, 0.5)
            for index in range(300)
        )
        harness = Harness()
        accepted = harness._accepted_exact_automation_delta_snapshot(
            {"device_param": object()}, object(), intended,
            ((149.0, 151.0),), 0.125
        )
        self.assertEqual(harness.reads, [(149.0, 2.0)])
        self.assertEqual(len(accepted), 300)
        self.assertEqual(accepted[150][2], 0.75)

    def test_exact_delta_normalizes_only_events_inside_the_changed_range(self):
        controls = type("Controls", (), {
            "x1": 0.5, "y1": 0.5, "x2": 0.5, "y2": 0.5,
        })()
        events = tuple(
            type("Event", (), {
                "time": float(index),
                "value": float(index) / 299.0,
                "control_coefficients": controls,
            })()
            for index in range(300)
        )

        class Envelope:
            def __init__(self):
                self.ranges = []
                self.value_calls = []

            def events_in_range(self, start, end):
                self.ranges.append((start, end))
                return tuple(
                    event for event in events
                    if event.time >= start and event.time <= end
                )

            def value_at_time(self, time_value):
                self.value_calls.append(time_value)
                return float(time_value) / 299.0

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _ordered_same_time_automation_events = extracted_method(
                "_ordered_same_time_automation_events"
            )
            _automation_event_records = extracted_method(
                "_automation_event_records"
            )
            _automation_event_fingerprint_from_records = extracted_method(
                "_automation_event_fingerprint_from_records"
            )
            _remember_automation_event_read = extracted_method(
                "_remember_automation_event_read"
            )
            _cached_automation_event_read = extracted_method(
                "_cached_automation_event_read"
            )
            _automation_steps_from_envelope_events = extracted_method(
                "_automation_steps_from_envelope_events"
            )
            _parameter_domain_values_from_envelope_events = extracted_method(
                "_parameter_domain_values_from_envelope_events"
            )
            _parameter_normalized_value_from_raw = extracted_method(
                "_parameter_normalized_value_from_raw"
            )
            _accepted_exact_automation_delta_snapshot = extracted_method(
                "_accepted_exact_automation_delta_snapshot"
            )
            _automation_steps_preserving_unchanged_vertical_values = extracted_method(
                "_automation_steps_preserving_unchanged_vertical_values"
            )

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: (step[0], step[5])))

            def _automation_step_tuple(self, step, _index=0):
                return tuple(step)

            def _debug_log(self, message):
                raise AssertionError(message)

        intended = tuple(
            (float(index), 0.125, float(index) / 299.0, 0.0, 0, index + 1,
             True, 0.5, 0.5, 0.5, 0.5)
            for index in range(300)
        )
        envelope = Envelope()
        accepted, raw_records = Harness()._accepted_exact_automation_delta_snapshot(
            {"device_param": type("Parameter", (), {"min": 0.0, "max": 1.0})()},
            envelope,
            intended,
            ((149.0, 151.0),),
            0.125,
            include_live_event_records=True
        )

        self.assertEqual(envelope.ranges, [(149.0, 151.0000001)])
        self.assertEqual(envelope.value_calls, [149.0, 150.0, 151.0])
        self.assertEqual(len(accepted), 300)
        self.assertEqual(len(raw_records), 3)

    def test_exact_delta_raw_fingerprint_is_patched_without_a_full_reread(self):
        class Harness:
            _merged_automation_event_records = extracted_method(
                "_merged_automation_event_records"
            )
            _automation_event_fingerprint_from_records = extracted_method(
                "_automation_event_fingerprint_from_records"
            )

        records = tuple(
            (float(index), 0.5, 0.5, 0.5, 0.5, 0.5)
            for index in range(300)
        )
        patch = (
            (149.0, 0.25, 0.1, 0.2, 0.3, 0.4),
            (150.0, 0.75, 0.6, 0.7, 0.8, 0.9),
            (151.0, 0.25, 0.2, 0.3, 0.4, 0.5),
        )
        harness = Harness()
        merged = harness._merged_automation_event_records(
            records, patch, ((149.0, 151.0),)
        )

        self.assertEqual(len(merged), 300)
        self.assertEqual(merged[149:152], patch)
        self.assertNotEqual(
            harness._automation_event_fingerprint_from_records(records),
            harness._automation_event_fingerprint_from_records(merged)
        )

    def test_stale_exact_delta_is_rejected_before_any_mutation(self):
        class Harness:
            _handle_exact_automation_delta = extracted_method(
                "_handle_exact_automation_delta"
            )

            def __init__(self):
                self.errors = []
                self.applied = False

            def _automation_payload_checksum(self, value):
                checksum = 0
                for byte in value.encode("ascii"):
                    checksum = ((checksum * 31) + byte) & 0x7fffffff
                return checksum

            def _automation_trace(self, *_args):
                pass

            def _resolve_automation_context(self, _token, _revision):
                return ({"control_index": 0}, object(), (), "NEW", "stale")

            def _automation_write_error_response(self, *args, **kwargs):
                self.errors.append((args, kwargs))

            def _reconstruct_exact_automation_delta(self, *_args):
                self.applied = True

        fields = ["D", "0", "CTX", "OLD", "0.125000", "D:0"]
        checksum = Harness()._automation_payload_checksum("|".join(fields))
        fields += ["1", "{:08X}".format(checksum), "9"]
        harness = Harness()
        harness._handle_exact_automation_delta(fields)
        self.assertFalse(harness.applied)
        self.assertEqual(harness.errors[0][1]["status"], "stale")

    def test_corrupted_exact_delta_is_retryable_transport_failure(self):
        class Harness:
            _handle_exact_automation_delta = extracted_method(
                "_handle_exact_automation_delta"
            )

            def __init__(self):
                self._automation_trace_pending_transfer = {
                    "token": "19", "dial": 4, "kind": "D",
                    "count1": 1, "checksum": 0x12345678,
                }
                self.errors = []

            def _automation_payload_checksum(self, _value):
                return 0x76543210

            def _automation_trace(self, *_args):
                pass

            def _automation_write_error_response(self, *args, **kwargs):
                self.errors.append((args, kwargs))

        harness = Harness()
        harness._handle_exact_automation_delta([
            "D", "4", "CTX", "REV", "0.125000", "D:0",
            "1", "12345678", "19",
        ])

        self.assertIsNone(harness._automation_trace_pending_transfer)
        self.assertEqual(harness.errors, [((4, "19"), {"status": "transport"})])

    def test_exact_delta_starts_clear_settle_writer_before_reading_acceptance(self):
        class Harness(AutomationRestoreSupport):
            AUTOMATION_EXACT_POST_COMMIT_SETTLE_TICKS = 2
            _handle_exact_automation_delta = extracted_method(
                "_handle_exact_automation_delta"
            )
            _spread_exact_automation_verticals = extracted_method(
                "_spread_exact_automation_verticals"
            )
            _finalize_exact_automation_delta = extracted_method(
                "_finalize_exact_automation_delta"
            )

            def __init__(self):
                self._automation_trace_pending_transfer = None
                self.range_write = None
                self.response = None
                self.traces = []
                self.stored = None
                self.scheduled = []
                self.accepted_reads = 0
                self.clip = type("Clip", (), {
                    "end_marker": 4.0,
                    "loop_end": 4.0,
                })()

            def _automation_payload_checksum(self, value):
                checksum = 0
                for byte in value.encode("ascii"):
                    checksum = ((checksum * 31) + byte) & 0x7fffffff
                return checksum

            def _automation_trace(self, transaction, stage, details=""):
                self.traces.append((transaction, stage, details))

            def _resolve_automation_context(self, _token, _revision):
                return ({
                    "control_index": 2,
                    "domain": (0.0, 4.0),
                    "clip": self.clip,
                    "device_param": object(),
                    "live_event_records": (),
                }, object(), ("baseline",), "OLD", "ok")

            def _reconstruct_exact_automation_delta(
                    self, _baseline, _entries, _domain):
                return ((
                    (0.0, 0.125, 0.2, 0.0, 1, 1, True,
                     0.5, 0.5, 0.5, 0.5),
                    (1.0, 0.125, 0.4, 0.0, 2, 2, True,
                     0.5, 0.5, 0.5, 0.5),
                    (1.0, 0.125, 0.7, 0.0, 3, 3, True,
                     0.1, 0.8, 0.7, 0.9),
                    (2.0, 0.125, 0.6, 0.0, 4, 4, True,
                     0.5, 0.5, 0.5, 0.5),
                    (5.0, 0.125, 0.8, 0.0, 5, 5, True,
                     0.5, 0.5, 0.5, 0.5),
                ), ((0.0, 2.0),))

            def _automation_write_state(self, _parameter):
                return (0, False)

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _start_settled_exact_automation_delta(
                    self, context, envelope, final_steps, intervals,
                    automation_before=None, required_domain_end=None,
                    trace_token=None, single_point_edit=False):
                self.range_write = (
                    context, envelope, final_steps, tuple(intervals),
                    automation_before, required_domain_end, trace_token
                )
                if required_domain_end is not None:
                    context["clip"].end_marker = required_domain_end
                state = {"started": True}
                self.schedule_message(
                    1,
                    lambda state=state:
                        self._finalize_exact_automation_delta(state)
                )
                return state

            def _automation_domain_for_clip(self, clip, _parameter):
                return (0.0, clip.end_marker)

            def _accepted_exact_automation_delta_snapshot(
                    self, _context, _envelope, final_steps, _intervals,
                    _duration, include_live_event_records=False):
                self.accepted_reads += 1
                self.assert_live_records = include_live_event_records
                return (tuple(final_steps), ((0.0, "event"),))

            def _automation_snapshot_revision(self, *_args):
                return "NEW"

            def _merged_automation_event_records(self, *_args):
                return ((0.0, "event"),)

            def _automation_event_fingerprint_from_records(self, records):
                return ("fingerprint", tuple(records))

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _store_authored_automation_steps(self, *_args):
                self.stored = _args[-1]

            def _send_exact_automation_delta_response(self, *args):
                self.response = args

            def _send_re_enable_automation_enabled(self, force=False):
                self.reported_button = force

            def _refresh_parameter_metadata_on_automation_change(self):
                pass

            def schedule_message(self, ticks, callback):
                self.scheduled.append((ticks, callback))

            def _handle_exact_automation_full_write(
                    self, fields, compact_response=False, write_intervals=None,
                    audit_steps=None):
                raise AssertionError("a point edit must not use the shape writer")

            def _automation_write_error_response(self, *_args, **_kwargs):
                raise AssertionError("valid delta must not be rejected")

        fields = ["D", "2", "CTX", "OLD", "0.125000", "R:0:0:entry"]
        checksum = Harness()._automation_payload_checksum("|".join(fields))
        fields += ["1", "{:08X}".format(checksum), "44"]
        harness = Harness()
        harness._handle_exact_automation_delta(fields)

        self.assertIsNotNone(harness.range_write)
        self.assertEqual(harness.range_write[2][-1][0], 5.0)
        self.assertEqual(
            [round(step[0], 6) for step in harness.range_write[2][1:3]],
            [0.99998, 1.0]
        )
        self.assertEqual(harness.range_write[3], ((0.0, 2.0),))
        self.assertEqual(harness.range_write[4], (0, False))
        self.assertEqual(harness.range_write[5], 5.0)
        self.assertEqual(harness.range_write[6], "44")
        self.assertEqual(harness.accepted_reads, 0)
        self.assertIsNone(harness.response)
        self.assertEqual(len(harness.scheduled), 1)
        self.assertEqual(harness.scheduled[0][0], 1)

        harness.scheduled.pop(0)[1]()

        self.assertEqual(harness.accepted_reads, 1)
        self.assertTrue(harness.reported_button)
        self.assertEqual(harness.scheduled, [])
        self.assertTrue(harness.assert_live_records)
        self.assertEqual(harness.stored[-1][0], 5.0)
        self.assertEqual(harness.response[0]["domain"], (0.0, 5.0))
        self.assertEqual(harness.response[3], "NEW")
        self.assertEqual(harness.response[-1], "44")
        self.assertIn(
            "delta_clear_sync",
            [stage for _transaction, stage, _details in harness.traces]
        )
        self.assertIn(
            "delta_vertical_spread",
            [stage for _transaction, stage, _details in harness.traces]
        )
        self.assertIn(
            "delta_settled",
            [stage for _transaction, stage, _details in harness.traces]
        )

    def test_automation_context_keeps_original_parameter_after_bank_change(self):
        parameter_a = type("Parameter", (), {"automation_state": 1})()
        parameter_b = type("Parameter", (), {"automation_state": 1})()
        envelope_a = object()

        class Clip:
            def automation_envelope(self, parameter):
                self.requested_parameter = parameter
                return envelope_a

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()

        class Harness:
            AUTOMATION_CONTEXT_MAX_AGE = 180.0
            _resolve_automation_context = extracted_method(
                "_resolve_automation_context"
            )

            def __init__(self):
                now = time.monotonic()
                self._automation_contexts = {
                    "CTX": {
                        "token": "CTX",
                        "clip_slot": slot,
                        "clip_slot_identity": id(slot),
                        "clip": clip,
                        "clip_identity": id(clip),
                        "device_param": parameter_a,
                        "parameter_identity": id(parameter_a),
                        "point_duration": 0.125,
                        "last_activity": now,
                    }
                }
                self.current_bank_parameter = parameter_b

            def _expire_automation_contexts(self):
                pass

            def _live_object_identity(self, value):
                return id(value)

            def _parameter_is_automatable(self, parameter):
                return parameter is not None and hasattr(parameter, "automation_state")

            def _automation_domain_for_clip(self, _clip, _parameter):
                return (0.0, 4.0)

            def _automation_envelope_supports_point_events(self, _envelope):
                return False

            def _automation_sorted_steps(self, steps):
                return tuple(steps)

            def _automation_snapshot_revision(self, _clip, parameter, _domain, _steps):
                return "A" if parameter is parameter_a else "B"

        harness = Harness()
        context, envelope, _steps, revision, status = harness._resolve_automation_context("CTX")
        self.assertEqual(status, "ok")
        self.assertIs(context["device_param"], parameter_a)
        self.assertIs(clip.requested_parameter, parameter_a)
        self.assertIs(envelope, envelope_a)
        self.assertEqual(revision, "A")

    def test_exact_context_validation_avoids_per_event_value_sampling(self):
        controls = type("Controls", (), {
            "x1": 0.5, "y1": 0.5, "x2": 0.5, "y2": 0.5,
        })()
        events = tuple(
            type("Event", (), {
                # Include a real same-time vertical pair: raw fingerprint
                # validation must not sample even that pair.
                "time": 0.0 if index < 2 else float(index - 1),
                "value": float(index) / 300.0,
                "control_coefficients": controls,
            })()
            for index in range(300)
        )

        class Envelope:
            def __init__(self):
                self.value_calls = 0

            def events_in_range(self, _start, _end):
                return events

            def value_at_time(self, _time):
                self.value_calls += 1
                return 0.5

        envelope = Envelope()
        parameter = type("Parameter", (), {"automation_state": 1})()

        class Clip:
            def automation_envelope(self, _parameter):
                return envelope

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()

        class Harness:
            _automation_events_in_closed_range = extracted_method(
                "_automation_events_in_closed_range"
            )
            _ordered_same_time_automation_events = extracted_method(
                "_ordered_same_time_automation_events"
            )
            _automation_live_event_fingerprint = extracted_method(
                "_automation_live_event_fingerprint"
            )
            _automation_event_records = extracted_method(
                "_automation_event_records"
            )
            _automation_event_fingerprint_from_records = extracted_method(
                "_automation_event_fingerprint_from_records"
            )
            _remember_automation_event_read = extracted_method(
                "_remember_automation_event_read"
            )
            _cached_automation_event_read = extracted_method(
                "_cached_automation_event_read"
            )
            _resolve_automation_context = extracted_method(
                "_resolve_automation_context"
            )

            def __init__(self):
                self._automation_contexts = {}

            def _expire_automation_contexts(self):
                pass

            def _live_object_identity(self, value):
                return id(value)

            def _parameter_is_automatable(self, value):
                return value is parameter

            def _automation_domain_for_clip(self, _clip, _parameter):
                return (0.0, 299.0)

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _automation_runtime_supports_point_events(self):
                return True

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        fingerprint = harness._automation_live_event_fingerprint(
            envelope, (0.0, 299.0), 0.125
        )
        harness._automation_contexts["CTX"] = {
            "token": "CTX",
            "clip_slot": slot,
            "clip_slot_identity": id(slot),
            "clip": clip,
            "clip_identity": id(clip),
            "device_param": parameter,
            "parameter_identity": id(parameter),
            "point_duration": 0.125,
            "domain": (0.0, 299.0),
            "snapshot": (),
            "revision": "REV",
            "live_fingerprint": fingerprint,
            "last_activity": time.monotonic(),
        }
        envelope.value_calls = 0
        _context, _envelope, _steps, revision, status = harness._resolve_automation_context(
            "CTX", "REV"
        )
        self.assertEqual(status, "ok")
        self.assertEqual(revision, "REV")
        self.assertEqual(envelope.value_calls, 0)

    def test_audio_automation_domain_includes_markers_source_and_warp_extremes(self):
        class Harness:
            _automation_domain_for_clip = extracted_method(
                "_automation_domain_for_clip"
            )

            def _decoupled_automation_info(self, _clip, _parameter):
                return None

            def _audio_clip_sample_end(self, _clip):
                return 19.0

        markers = (
            type("WarpMarker", (), {"beat_time": -3.0})(),
            type("WarpMarker", (), {"beat_time": 21.0})(),
        )
        clip = type("AudioClip", (), {
            "is_audio_clip": True,
            "start_time": -1.0,
            "start_marker": 2.0,
            "loop_start": 4.0,
            "length": 12.0,
            "end_marker": 10.0,
            "loop_end": 8.0,
            "warp_markers": markers,
        })()
        self.assertEqual(
            Harness()._automation_domain_for_clip(clip, object()),
            (-3.0, 21.0)
        )

    def test_exact_pencil_events_make_linear_points_with_vertical_boundary_guards(self):
        class Envelope:
            def __init__(self):
                self.deleted = []

            def value_at_time(self, _time):
                return 0.0

            def delete_events_in_range(self, start, end):
                self.deleted.append((start, end))

        class Harness:
            _write_incremental_automation_pencil_event_interval = extracted_method(
                "_write_incremental_automation_pencil_event_interval"
            )

            def __init__(self):
                self.created = []
                self.decoupled_info = None

            def _automation_envelope_supports_point_events(self, _envelope):
                return True

            def _decoupled_automation_info(self, _clip, _parameter):
                return self.decoupled_info

            def _positive_mod(self, value, modulus):
                return value % modulus

            def _create_linear_automation_event(self, _envelope, time_value, raw_value):
                self.created.append((time_value, raw_value))

            def _parameter_target_value_from_normalized(self, parameter, value):
                return parameter.min + ((parameter.max - parameter.min) * value)

        envelope = Envelope()
        harness = Harness()
        state = {
            "envelope": envelope,
            "device_param": type("Parameter", (), {"min": -48.0, "max": 48.0})(),
            "clip": object(),
            "loop_start": 0.0,
            "loop_end": 4.0,
        }
        point_a = (1.0, 0.03125, 0.2, 0.0, 20, 20)
        point_b = (1.5, 0.03125, 0.8, 0.0, 21, 21)

        self.assertTrue(
            harness._write_incremental_automation_pencil_event_interval(
                state, point_a, point_b
            )
        )
        self.assertEqual(envelope.deleted, [(0.9999, 1.5001)])
        self.assertEqual(
            [time_value for time_value, _raw_value in harness.created],
            [0.9999, 1.0, 1.5, 1.5001]
        )
        for (_, actual), expected in zip(harness.created, (0.0, -28.8, 28.8, 0.0)):
            self.assertAlmostEqual(actual, expected)

        envelope.deleted = []
        harness.created = []
        harness.decoupled_info = {
            "note_start": 0.0,
            "automation_length": 1.0,
            "physical_length": 2.0,
            "physical_end": 2.0,
        }
        wrapped_a = (0.25, 0.03125, 0.2, 0.0, 20, 20)
        wrapped_b = (0.5, 0.03125, 0.8, 0.0, 21, 21)
        self.assertTrue(
            harness._write_incremental_automation_pencil_event_interval(
                state, wrapped_a, wrapped_b
            )
        )
        self.assertEqual(
            envelope.deleted,
            [(0.2499, 0.5001), (1.2499, 1.5001)]
        )
        self.assertEqual(
            [time_value for time_value, _ in harness.created],
            [0.2499, 0.25, 0.5, 0.5001, 1.2499, 1.25, 1.5, 1.5001]
        )

    def test_incremental_pencil_writes_only_the_new_physical_interval(self):
        class Envelope:
            def __init__(self):
                self.inserted = []

            def insert_step(self, time_value, duration, value):
                self.inserted.append((time_value, duration, value))

        harness = AutomationPencilWriterHarness()
        envelope = Envelope()
        state = {
            "envelope": envelope,
            "device_param": object(),
            "clip": object(),
            "loop_end": 4.0,
            "sample_duration": 0.25,
            "point_duration": 0.5,
        }
        point_a = (1.0, 0.5, 0.2, 0.0, 20, 20)
        point_b = (1.5, 0.5, 0.8, 0.0, 21, 21)

        self.assertTrue(harness._write_incremental_automation_pencil_interval(state, None, point_a))
        self.assertEqual([entry[0] for entry in envelope.inserted], [1.0])

        envelope.inserted = []
        self.assertTrue(harness._write_incremental_automation_pencil_interval(state, point_a, point_b))
        self.assertEqual([entry[0] for entry in envelope.inserted], [1.0, 1.25, 1.5])
        self.assertEqual(harness.neutralized[-1][:2], (1.0, 1.5))
        self.assertEqual(harness.logs, [])

    def test_incremental_pencil_keeps_completed_point_and_replaces_only_new_interval(self):
        harness = AutomationPencilMergeHarness()
        original = (
            (0.0, 0.03125, 0.1, 0.0, 1, 1),
            (0.5, 0.03125, 0.4, 0.0, 2, 2),
            (1.0, 0.03125, 0.7, 0.0, 3, 3),
            (1.5, 0.03125, 0.9, 0.0, 4, 4),
        )
        point_a = (0.5, 0.03125, 0.2, 0.0, 20, 20)
        after_a = harness._merge_incremental_automation_pencil_point(original, None, point_a)
        point_b = (1.0, 0.03125, 0.8, 0.0, 21, 21)
        after_b = harness._merge_incremental_automation_pencil_point(after_a, point_a, point_b)

        self.assertEqual([step[0] for step in after_b], [0.0, 0.5, 1.0, 1.5])
        self.assertEqual(next(step for step in after_b if step[0] == 0.5), point_a)
        self.assertEqual(next(step for step in after_b if step[0] == 1.0), point_b)
        self.assertEqual(next(step for step in after_b if step[0] == 1.5), original[-1])

    def test_incremental_pencil_break_preserves_entries_and_resets_interpolation(self):
        class Harness:
            _handle_automation_pencil_message = extracted_method(
                "_handle_automation_pencil_message"
            )

            def __init__(self):
                self._automation_pencil_stroke = {
                    "stroke_id": 12,
                    "last_point": (1.0, 0.03125, 0.5, 0.0, 9, 9),
                    "entries": ["1:1.000000:0.500000:9:9"],
                }

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        harness._handle_automation_pencil_message(["P", "R", "12"])

        self.assertIsNone(harness._automation_pencil_stroke["last_point"])
        self.assertEqual(
            harness._automation_pencil_stroke["entries"],
            ["1:1.000000:0.500000:9:9"]
        )

    def test_flin_column_velocity_deviation_uses_the_eighth_wire_field(self):
        harness = FlinColumnHarness()
        payload = b"v2|column|0|3|101|82|4|-27"
        harness._handle_flin_command([0xF0, 0x3E, *payload, 0xF7])

        self.assertEqual(harness.column["velocity"], 101)
        self.assertEqual(harness.column["probability"], 82)
        self.assertEqual(harness.column["duration_steps"], 4)
        self.assertEqual(harness.column["velocity_deviation"], -27)
        self.assertTrue(harness.saved)

    def test_chunk_streams_are_isolated_by_manufacturer_id(self):
        harness = SysExHarness()
        harness.handle_sysex([0xF0, 14, ord("$"), 1, 2, 0xF7])
        harness.handle_sysex([0xF0, 35, ord("$"), 10, 11, 0xF7])
        harness.handle_sysex([0xF0, 14, ord("_"), 3, 0xF7])
        harness.handle_sysex([0xF0, 35, ord("_"), 12, 0xF7])

        self.assertEqual(
            harness.received,
            [
                [0xF0, 14, 1, 2, 3, 0xF7],
                [0xF0, 35, 10, 11, 12, 0xF7],
            ],
        )

    def test_automation_trace_is_quiet_without_the_diagnostic_switch(self):
        class Harness:
            _automation_trace = extracted_method("_automation_trace")

            def __init__(self):
                self.logs = []

            def log_message(self, message):
                self.logs.append(message)

        harness = Harness()
        harness._automation_trace("77", "delta_audit", "exact=1")
        self.assertEqual(harness.logs, [])

    def test_automation_trace_correlates_app_intent_with_received_chunk_counts(self):
        harness = AutomationTransferTraceHarness()
        trace_payload = "T|77|2|S|4|3|2|10|3|00ABCDEF"
        harness._set_automation_envelope(
            [0xF0, 0x32, *trace_payload.encode("ascii"), 0xF7]
        )
        self.assertEqual(
            harness._automation_trace_pending_transfer["token"], "77"
        )

        payload = list(b"S|77|shape")
        harness.handle_sysex([0xF0, 0x32, ord("$"), *payload[:3], 0xF7])
        harness.handle_sysex([0xF0, 0x32, ord("$"), *payload[3:7], 0xF7])
        harness.handle_sysex([0xF0, 0x32, ord("_"), *payload[7:], 0xF7])

        self.assertEqual(
            harness.received,
            [[0xF0, 0x32, *payload, 0xF7]]
        )
        self.assertTrue(any(
            "tx=77 stage=app_intent" in entry for entry in harness.logs
        ))
        self.assertTrue(any(
            "tx=77 stage=chunk_start" in entry for entry in harness.logs
        ))
        self.assertTrue(any(
            "tx=77 stage=chunk_final" in entry
            and "packets=3" in entry
            and "bytes=10" in entry
            and "packet_match=1" in entry
            and "byte_match=1" in entry
            for entry in harness.logs
        ))

        harness.received = []
        harness.logs = []
        harness._set_automation_envelope(
            [0xF0, 0x32, *trace_payload.encode("ascii"), 0xF7]
        )
        harness.handle_sysex([0xF0, 0x32, ord("$"), *payload[:4], 0xF7])
        harness.handle_sysex([0xF0, 0x32, ord("_"), *payload[7:], 0xF7])
        self.assertTrue(any(
            "stage=chunk_final" in entry
            and "packets=2" in entry
            and "bytes=7" in entry
            and "packet_match=0" in entry
            and "byte_match=0" in entry
            for entry in harness.logs
        ))

    def test_automation_trace_accepts_compact_delta_intent(self):
        harness = AutomationTransferTraceHarness()
        trace_payload = "T|81|5|D|6|0|0|479|10|31659FAD"
        harness._set_automation_envelope(
            [0xF0, 0x32, *trace_payload.encode("ascii"), 0xF7]
        )

        self.assertEqual(
            harness._automation_trace_pending_transfer,
            {
                "token": "81",
                "dial": 5,
                "kind": "D",
                "count1": 6,
                "count2": 0,
                "count3": 0,
                "payload_bytes": 479,
                "packet_count": 10,
                "checksum": 0x31659FAD,
            }
        )

    def test_generated_binary_shape_survives_two_short_chunks_exactly(self):
        harness = AutomationTransferTraceHarness()
        payload = [0x47, 1, 0] + [
            (index * 37) & 0x7F for index in range(76)
        ]

        harness.handle_sysex([
            0xF0, 0x32, ord("$"), *payload[:48], 0xF7
        ])
        harness.handle_sysex([
            0xF0, 0x32, ord("_"), *payload[48:], 0xF7
        ])

        self.assertEqual(
            harness.received,
            [[0xF0, 0x32, *payload, 0xF7]]
        )

    def test_single_final_chunk_is_a_complete_transfer(self):
        harness = SysExHarness()
        record = [1] * 11
        harness.handle_sysex([0xF0, 14, ord("_"), *record, 0xF7])
        self.assertEqual(harness.received, [[0xF0, 14, *record, 0xF7]])

    def test_single_final_native_note_transfer_is_not_dropped(self):
        harness = SysExHarness()
        command = note_transfer_message("duplicate", 9, 2000, [0x12345])
        harness.handle_sysex([0xF0, 0x5C, ord("_"), *command[2:-1], 0xF7])
        self.assertEqual(harness.received, [command])

    def test_direct_note_records_cannot_be_mistaken_for_chunk_markers(self):
        harness = SysExHarness()
        add_with_pitch_36 = [0xF0, 14, ord("$"), *([1] * 10), 0xF7]
        remove_with_id_low_byte_36 = [0xF0, 15, ord("$"), 0, 0, 0, 0, 0xF7]
        modify_with_id_low_byte_95 = [0xF0, 16, ord("_"), *([1] * 15), 0xF7]

        harness.handle_sysex(add_with_pitch_36)
        harness.handle_sysex(remove_with_id_low_byte_36)
        harness.handle_sysex(modify_with_id_low_byte_95)

        self.assertEqual(
            harness.received,
            [add_with_pitch_36, remove_with_id_low_byte_36, modify_with_id_low_byte_95],
        )
        self.assertEqual(harness._sysex_buffers, {})

    def test_note_modify_and_remove_keep_committed_chunk_framing(self):
        specs = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
        chunked_ids = {
            spec.manufacturer_id
            for spec in specs.values()
            if spec.framing in ("chunkedText", "chunkedBinary", "chunkedMixed")
        }
        self.assertIn(15, chunked_ids)
        self.assertIn(16, chunked_ids)

    def test_direct_note_modify_reaches_live_note_by_full_id(self):
        class Note:
            note_id = 0x12345F
            pitch = 60
            start_time = 0.0
            duration = 0.25
            velocity = 70
            mute = False
            probability = 1.0
            velocity_deviation = 0

        note = Note()

        class Clip:
            start_time = 0.0
            start_marker = 0.0
            loop_start = 0.0
            loop_end = 4.0
            end_marker = 4.0
            length = 4.0

            notes = (note,)

            def get_notes_extended(self, *_):
                return self.notes

            def apply_note_modifications(self, notes):
                self.applied = tuple(notes)

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        song = type("Song", (), {"view": type("View", (), {"highlighted_clip_slot": slot})()})()

        class Harness:
            SYSEX_APP_TO_REMOTE = PROTOCOL_REGISTRY["TAP_SYSEX_APP_TO_REMOTE"]
            CHUNKED_INCOMING_SYSEX_IDS = (14, 15, 16)
            SYSEX_CHUNK_INACTIVITY_TIMEOUT = 2.0
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 1024
            SYSEX_CHUNK_MAX_ASSEMBLED_BYTES_BY_ID = {}
            NOTE_FLAG_MUTE = 0x01
            NOTE_FLAG_NEGATIVE_START = 0x02
            NOTE_FLAG_NEGATIVE_DURATION = 0x04
            NOTE_FLAG_NEGATIVE_VELOCITY_DEVIATION = 0x08
            clip_length_trick = 1.0
            handle_sysex = extracted_method("handle_sysex")
            _handle_full_sysex = extracted_method("_handle_full_sysex")
            _from_5_7bit_bytes = extracted_method("_from_5_7bit_bytes")
            _from_3_7bit_magnitude = extracted_method("_from_3_7bit_magnitude")
            _value_from_magnitude = extracted_method("_value_from_magnitude")

            def __init__(self):
                self.invalidations = []

            def song(self):
                return song

            def _debug_log(self, _message):
                pass

            def _decoupled_automation_info(self, _clip):
                return None

            _mutator_allows_source_note_time = extracted_method("_mutator_allows_source_note_time")
            _folded_note_time = extracted_method("_folded_note_time")
            _positive_mod = extracted_method("_positive_mod")
            source_range = None
            source_range_reads = 0

            def _mutator_source_note_range(self, _clip):
                self.source_range_reads += 1
                return self.source_range

            def _invalidate_selected_clip(self, *fields, **options):
                self.invalidations.append((fields, options))

        def five_byte(value):
            return [(value >> (shift * 7)) & 0x7F for shift in range(5)]

        def magnitude(value):
            return [(value >> 14) & 0x7F, (value >> 7) & 0x7F, value & 0x7F]

        record = (
            five_byte(note.note_id)
            + [64]
            + magnitude(500)
            + magnitude(750)
            + [111, 96, 27, 0x08]
        )
        harness = Harness()
        harness.handle_sysex([0xF0, 16, ord("_")] + record + [0xF7])

        self.assertEqual(note.pitch, 64)
        self.assertEqual(note.start_time, 0.5)
        self.assertEqual(note.duration, 0.75)
        self.assertEqual(note.velocity, 111)
        self.assertAlmostEqual(note.probability, 96 / 127.0)
        self.assertEqual(note.velocity_deviation, -27)
        self.assertEqual(clip.applied, (note,))
        self.assertEqual(harness.invalidations, [(("notes",), {"immediate": True})])

        # Live must see both lengths in one apply after the final chunk,
        # regardless of the number of records packed in each chunk.
        second = Note()
        second.note_id = 0x123424
        clip.notes = (note, second)
        second_record = five_byte(second.note_id) + [60] + magnitude(0) + magnitude(1250) + [70, 127, 0, 0]
        harness.handle_sysex([0xF0, 16, ord("$")] + second_record + [0xF7])
        self.assertEqual(second.duration, 0.25)
        self.assertEqual(len(harness.invalidations), 1)
        record[9:12] = magnitude(875)
        harness.handle_sysex([0xF0, 16, ord("_")] + record + [0xF7])
        self.assertEqual(clip.applied, (note, second))
        self.assertEqual((note.duration, second.duration), (0.875, 1.25))
        self.assertEqual(len(harness.invalidations), 2)

        # One packed final, with $ and _ as ID bytes and an unknown ID.
        # Keep the original objects, untouched notes, and incoming edit order.
        third = Note()
        third.note_id = 800
        third.start_time = 3
        clip.notes = (third, note, second)
        record[9:12] = magnitude(1000)
        unknown = five_byte(700) + record[5:]
        harness.source_range_reads = 0
        harness.handle_sysex(tuple([0xF0, 16, 95] + second_record + unknown + record + [0xF7]))
        self.assertEqual(clip.applied, clip.notes)
        self.assertEqual((note.duration, second.duration, third.duration), (1.0, 1.25, 0.25))
        self.assertEqual(harness.source_range_reads, 1)
        self.assertEqual(len(harness.invalidations), 3)

        harness.source_range = (0, 2)
        locked = five_byte(third.note_id) + record[5:]
        forbidden_destination = record[:6] + magnitude(2500) + record[9:]
        harness.handle_sysex([0xF0, 16, 95] + locked + forbidden_destination + [0xF7])
        self.assertEqual(len(harness.invalidations), 3)
        self.assertEqual((note.start_time, third.start_time), (0.5, 3))

        clip.remove_notes_by_id = lambda ids: setattr(clip, "removed", tuple(ids))
        ids = [second.note_id, 700, third.note_id, note.note_id]
        remove = [byte for value in ids for byte in five_byte(value)]
        harness.handle_sysex([0xF0, 15, 95] + remove + [0xF7])
        self.assertEqual(clip.removed, (second.note_id, note.note_id))
        self.assertEqual(len(harness.invalidations), 4)

        # A decoupled clip deletes all pitch-matched repetitions within
        # half a millisecond of a requested folded start, in Live order.
        harness._decoupled_automation_info = lambda _: {
            "note_start": 0.0, "note_length": 2.0, "physical_length": 6.0
        }
        third.pitch = note.pitch
        third.start_time = 2.50049
        harness.handle_sysex([0xF0, 15, 95] + five_byte(note.note_id) + [0xF7])
        self.assertEqual(clip.removed, (third.note_id, note.note_id))
        third.start_time = 2.50051
        harness.handle_sysex([0xF0, 15, 95] + five_byte(note.note_id) + [0xF7])
        self.assertEqual(clip.removed, (note.note_id,))

    def test_packed_note_chunks_reconstruct_complete_records_in_order(self):
        for manufacturer, width in ((14, 11), (15, 5), (16, 16)):
            capacity = 48 // width
            for count in (1, capacity, capacity + 1, capacity * 2, 2048):
                harness = SysExHarness()
                harness.SYSEX_CHUNK_MAX_ASSEMBLED_BYTES = 524288
                records = [
                    [36 if i % 2 == 0 else 95] + [i % 128] * (width - 1)
                    for i in range(count)
                ]
                for start in range(0, count, capacity):
                    data = [byte for record in records[start:start + capacity] for byte in record]
                    marker = 95 if start + capacity >= count else 36
                    self.assertLessEqual(len(data), 48)
                    self.assertEqual(harness.received, [])
                    harness.handle_sysex(tuple([0xF0, manufacturer, marker] + data + [0xF7]))
                self.assertEqual(harness.received, [
                    [0xF0, manufacturer] + [byte for record in records for byte in record] + [0xF7]
                ])

    def test_unrelated_non_chunked_message_does_not_cancel_active_stream(self):
        harness = SysExHarness()
        harness.handle_sysex([0xF0, 14, ord("$"), 1, 0xF7])
        harness.handle_sysex([0xF0, 99, 7, 0xF7])
        harness.handle_sysex([0xF0, 14, ord("_"), 2, 0xF7])
        self.assertEqual(harness.received[-1], [0xF0, 14, 1, 2, 0xF7])

    def test_immediate_command_clears_only_its_own_partial_stream(self):
        harness = SysExHarness()
        harness.handle_sysex([0xF0, 0x3C, ord("$"), 1, 2, 0xF7])
        harness.handle_sysex([0xF0, 0x3C, ord("Q"), 9, 0xF7])

        self.assertNotIn(0x3C, harness._sysex_buffers)
        self.assertEqual(harness.received, [[0xF0, 0x3C, ord("Q"), 9, 0xF7]])

    def test_oversized_stream_is_discarded(self):
        harness = SysExHarness()
        harness.handle_sysex([0xF0, 14, ord("$"), *([1] * 30), 0xF7])
        harness.handle_sysex([0xF0, 14, ord("$"), 2, 2, 2, 0xF7])
        harness.handle_sysex([0xF0, 14, ord("_"), 3, 0xF7])
        self.assertEqual(harness.received, [])
        self.assertTrue(any("oversized" in item for item in harness.logs))

    def test_proven_remote_chunk_limit_is_unchanged(self):
        class_node = tap_class_node()
        assignment = next(
            node for node in class_node.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "SYSEX_OUTGOING_MAX_CHUNK_LENGTH" for target in node.targets)
        )
        self.assertEqual(ast.literal_eval(assignment.value), 240)

    def test_visual_feedback_reads_each_clip_once_and_keeps_time_units(self):
        from types import SimpleNamespace as Item

        class Harness:
            _session_clip_motion = extracted_method("_session_clip_motion")
            _visible_clip_position_bytes = extracted_method("_visible_clip_position_bytes")
            _positive_mod = extracted_method("_positive_mod")
            _clip_position_feedback_track_indexes = (0, 1, 2)
            reads = 0

            def song(self):
                return song

            def _decoupled_automation_info(self, clip):
                self.reads += 1
                return getattr(clip, "info", None)

        midi = Item(looping=True, loop_start=2, loop_end=6, playing_position=4, is_audio_clip=False)
        audio = Item(looping=False, start_marker=1, end_marker=5, playing_position=2,
                     is_audio_clip=True, warping=False)
        folded = Item(looping=True, info={"note_length": 2, "note_start": 1},
                      playing_position=6, is_audio_clip=True, warping=True)
        song = Item(tempo=120, tracks=[
            Item(playing_slot_index=0, clip_slots=[Item(has_clip=True, clip=clip)])
            for clip in (midi, audio, folded)
        ])
        harness = Harness()
        self.assertEqual(harness._visible_clip_position_bytes(), (3, [
            0, 64, 0, 64, 8, 39,
            1, 0, 0, 32, 68, 19,
            2, 64, 0, 64, 16, 78,
        ]))
        self.assertEqual(harness.reads, 3)
        midi.loop_end = 10
        song.tempo = 60
        self.assertEqual(harness._session_clip_motion(midi, True, song), (0.25, 0.125))
        del midi.playing_position
        self.assertEqual(harness._session_clip_motion(midi, True, song), (0.0, 0.125))
        del audio.warping
        self.assertEqual(harness._session_clip_motion(audio, False, song), (0.25, 0.0))

    def test_visual_frames_preserve_high_scene_and_velocity_bits(self):
        class Harness:
            _visible_clip_position_bytes = extracted_method("_visible_clip_position_bytes")
            _send_visual_feedback_frame = extracted_method("_send_visual_feedback_frame")
            _clip_position_feedback_enabled = True
            _clip_position_feedback_track_indexes = (0,)
            _last_visual_feedback_payload = None
            packets = []
            playing = True
            velocity = 0.0

            def song(self):
                return self

            def _song_is_playing(self):
                return self.playing

            def _session_clip_motion(self, clip, looping, song):
                return 1.0, self.velocity

            def _send_binary_sys_ex_message(self, payload, route):
                self.packets.append((route, payload))

        class Track:
            looping = True
            has_clip = True
            playing_slot_index = 0

        harness, track = Harness(), Track()
        track.clip = track
        track.clip_slots = [track] * 16384
        harness.tracks = [track]
        for scene, expected in [(15, [79]), (16, [80, 1]), (1023, [95, 63]),
                                (1024, [80, 64, 1]), (16383, [95, 127, 15])]:
            track.playing_slot_index = scene
            self.assertEqual(harness._visible_clip_position_bytes(), (1, [0] + expected + [127, 127, 0, 0]))
        harness.velocity = 209.7151
        harness._send_visual_feedback_frame()
        harness._send_visual_feedback_frame()
        self.assertEqual(harness.packets, [(0x49, (68, 1, 0, 127, 127, 15, 127, 127, 127, 127, 127))])
        harness.playing = False
        track.playing_slot_index = -1
        harness._send_visual_feedback_frame()
        self.assertEqual(harness.packets[-1], (0x49, (4, 0)))

    def test_ascii_sysex_names_still_normalize_whitespace_and_keep_brackets(self):
        class Harness:
            _sanitize_sysex_text = extracted_method("_sanitize_sysex_text")
            SYSEX_MULTI_SPACE_RE = re.compile(r'\s{2,}')

        self.assertEqual(Harness()._sanitize_sysex_text("   Piano (B)  [dry]\t\t1  "), "Piano (B) [dry] 1")

    def test_binary_packets_validate_before_sending_any_chunks(self):
        class Harness:
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 4
            _send_binary_sys_ex_message = extracted_method("_send_binary_sys_ex_message")
            _send_chunked_binary_sys_ex_message = extracted_method("_send_chunked_binary_sys_ex_message")
            messages = []

            def _send_tap_midi(self, message):
                self.messages.append(message)

        harness = Harness()
        for byte in [-1, 128, 256, 1.5]:
            payload = [1, 2, 3, 4, byte]
            harness._send_binary_sys_ex_message(payload, 0x49)
            harness._send_chunked_binary_sys_ex_message(payload, 0x0E)
        self.assertEqual(harness.messages, [])
        harness._send_chunked_binary_sys_ex_message([], 0x0E)
        harness._send_chunked_binary_sys_ex_message(range(8), 0x0E)
        self.assertEqual(harness.messages, [
            (0xF0, 0x0E, 1, ord("!"), 0xF7),
            (0xF0, 0x0E, 1, ord("$"), 0, 1, 2, 3, 0xF7),
            (0xF0, 0x0E, 1, ord("_"), 4, 5, 6, 7, 0xF7),
        ])

    def test_large_binary_metadata_uses_bounded_ordered_chunks(self):
        class Harness:
            SYSEX_OUTGOING_MAX_CHUNK_LENGTH = 240
            _send_chunked_binary_sys_ex_message = extracted_method(
                "_send_chunked_binary_sys_ex_message"
            )

            def __init__(self):
                self.messages = []

            def _send_midi(self, message):
                self.messages.append(tuple(message))

            def _send_tap_midi(self, message):
                self._send_midi(message)

        payload = tuple(index & 0x7F for index in range(600))
        harness = Harness()
        harness._send_chunked_binary_sys_ex_message(payload, 0x0E)

        self.assertEqual(len(harness.messages), 3)
        self.assertEqual(
            [message[3] for message in harness.messages],
            [ord("$"), ord("$"), ord("_")]
        )
        self.assertTrue(all(len(message[4:-1]) <= 240 for message in harness.messages))
        self.assertEqual(
            tuple(byte for message in harness.messages for byte in message[4:-1]),
            payload
        )

        direct = Harness()
        direct._send_chunked_binary_sys_ex_message((1, 2, 3), 0x0E)
        self.assertEqual(direct.messages, [(0xF0, 0x0E, 0x01, ord("!"), 1, 2, 3, 0xF7)])

    def test_startup_announces_until_first_probe_then_ordinary_probes_are_ack_only(self):
        announce = extracted_method("_announce_project_ready")
        connect = extracted_method("_connection_established")
        surface = Mock(was_initialized=False)
        announce(surface)
        surface._send_sys_ex_message.assert_called_once_with("R|63", 0x56)
        connect(surface, 100)
        connect(surface, 0)
        announce(surface)
        connect(surface, 100)
        self.assertEqual(surface._send_sys_ex_message.call_count, 1)
        self.assertEqual(surface._send_midi.call_count, 2)
        surface._send_midi.assert_called_with((0x93, 1, 63))
        surface._send_current_project_state.assert_called_once_with()
        surface._initialize_buttons.assert_called_once_with()
        surface._check_for_new_song.assert_called_once_with()

    def test_rebinding_visible_channels_seeds_levels_toggles_and_missing_sends(self):
        create_slider = extracted_method("_create_mixer_automation_control")
        create_toggle = extracted_method("_create_mixer_toggle_control")
        create_slider.__globals__.update(SliderElement=Mock(), MIDI_CC_TYPE=1)
        create_toggle.__globals__.update(ButtonElement=Mock(), MIDI_CC_TYPE=1)
        surface = Mock(_mixer_automation_controls=[])
        surface._mixer_parameter.return_value = object()
        surface._parameter_normalized_value.return_value = 0.5
        surface._mixer_track.return_value = SimpleNamespace(mute=True, solo=False)
        create_slider(surface, "slider", 2, 0, "track", 0, "volume")
        create_toggle(surface, 6, 0, "track", 0, "mute")
        create_toggle(surface, 8, 24, "return", 0, "solo")
        surface._mixer_parameter.return_value = None
        create_slider(surface, "slider", 4, 0, "track", 0, "send", 1)
        self.assertEqual([call.args for call in surface.send_cc.call_args_list],
                         [(0, 2, 63.5), (0, 6, 127), (24, 8, 0), (0, 4, 0)])

    def test_project_rebind_replaces_old_device_even_for_virtual_track_controls(self):
        send = extracted_method("_send_selected_device_state")
        track = SimpleNamespace(devices=[object()], view=SimpleNamespace(selected_device=None))
        surface = Mock(mixer_status=False)
        surface.song.return_value.view.selected_track = track
        surface._track_device_is_selected.return_value = False
        send(surface, rebind=True)
        surface._device.set_device.assert_called_once_with(track.devices[0])
        surface._connect_device_controls.assert_called_once_with()
        surface._on_device_changed.assert_called_once_with()
        surface._track_device_is_selected.return_value = True
        track.devices.clear()
        send(surface, rebind=True)
        surface._device.set_device.assert_called_with(None)
        self.assertEqual(surface._on_device_changed.call_count, 2)

    def test_track_metadata_listeners_follow_the_objects_including_returns_and_main(self):
        sync = extracted_method("_sync_track_metadata_listeners")
        surface = Mock(_track_metadata_subjects=set())
        track, old_return, new_return, main = [object() for _ in range(4)]
        sync(surface, [track, old_return, main])
        sync(surface, [track, new_return, main])
        sync(surface, [track, new_return, main])
        self.assertEqual(surface._ensure_song_listener.call_count, 8)
        self.assertEqual(surface._remove_song_listener.call_count, 2)
        surface._remove_song_listener.assert_any_call(old_return, "name", surface._on_color_name_changed)
        surface._ensure_song_listener.assert_any_call(new_return, "color", surface._on_color_name_changed)
        sync(surface, [])
        self.assertEqual(surface._remove_song_listener.call_count, 8)

    def test_set_replacement_clears_track_keys_and_rebinds_before_one_snapshot(self):
        check = extracted_method("_check_for_new_song")
        same = extracted_method("_same_live_set")
        song = SimpleNamespace(master_track=object(), tracks=[object()], view=object())
        surface = Mock(
            was_initialized=True, song_instance=song, _song_master_track=song.master_track,
            _simpler_waveform_generation=0, _audio_clip_waveform_generation=0,
            _decoupled_automation_recording_generation=0, mixer_status=False,
            _track_control_selection_by_track={1: True}, _track_control_bank_index_by_track={1: 3},
            _track_midi_control_values_by_track={1: {"slide": 1}}, _sysex_buffers={5: "old"},
        )
        surface.song.return_value = song
        surface._same_live_set.side_effect = lambda current: same(surface, current)
        surface._check_for_new_song.side_effect = lambda: check(surface)
        self.assertFalse(check(surface))
        # A Set may have the same Song proxy, same track count and reused keys.
        song.master_track = object()
        song.view = object()
        extracted_method("_send_project")(surface, 100)
        self.assertIs(surface._on_selected_track_changed.subject, song.view)
        self.assertEqual(surface._track_control_selection_by_track, {})
        self.assertEqual(surface._track_control_bank_index_by_track, {})
        self.assertEqual(surface._track_midi_control_values_by_track, {})
        self.assertEqual(surface._sysex_buffers, {})
        self.assertFalse(check(surface))
        surface._send_current_project_state.assert_called_once_with()
        actions = [call[0] for call in surface.method_calls]
        self.assertLess(actions.index("_remove_song_listeners"), actions.index("_ensure_song_listeners"))
        self.assertLess(actions.index("_register_clip_listeners"), actions.index("_send_current_project_state"))
        surface.song.return_value = SimpleNamespace(master_track=object(), tracks=[], view=object())
        self.assertTrue(check(surface))
        self.assertEqual(surface._send_current_project_state.call_count, 2)

    def test_wide_index_records_are_exact_and_support_more_than_127_scenes(self):
        harness = WideIndexHarness()
        message = [0xF0, 0x0A, 0, 1, 0, 1, 0, 0, 0xF7]
        decoded = harness._decode_wide_index_message(message, 0, 2)
        self.assertEqual(decoded, ([], [128, 16384]))
        self.assertIsNone(harness._decode_wide_index_message(message[:-2] + [0xF7], 0, 2))

    def test_project_snapshot_sends_topology_then_selection_then_device_and_grid(self):
        surface = Mock(_project_snapshot_generation=0, seq_status=False, _simpler_device=None)
        track = SimpleNamespace(has_midi_input=True)
        song = SimpleNamespace(
            tracks=[object(), track], return_tracks=[], scenes=[object(), object(), object()],
            view=SimpleNamespace(selected_track=track)
        )
        song.view.selected_scene = song.scenes[2]
        surface.song.return_value = song
        surface._find_track_index.side_effect = lambda item, items: str(items.index(item))
        surface._send_selected_track_state.side_effect = lambda: selected(surface)
        selected = extracted_method("_send_selected_track_state")
        send = extracted_method("_send_current_project_state")
        send(surface)
        self.assertEqual(
            [call.args for call in surface._send_sys_ex_message.call_args_list],
            [("B|1|2|0|3", 0x56), ("1", 0x0B), ("E|1", 0x56)]
        )
        surface._send_selected_clip_slot.assert_called_once_with("2")
        surface._set_up_notes_playing.assert_called_once_with(track)
        surface._send_selected_device_state.assert_called_once_with(rebind=True)
        actions = [call[0] for call in surface.method_calls]
        order = ["_update_mixer_and_tracks", "_send_scene_names", "_send_selected_track_index",
                 "_send_selected_clip_slot", "_send_selected_device_state", "_update_clip_slots"]
        indexes = [actions.index(name) for name in order]
        self.assertEqual(indexes, sorted(indexes))
        self.assertLess(actions.index("_send_sys_ex_message"), indexes[0])
        self.assertGreater(len(actions) - 1 - actions[::-1].index("_send_sys_ex_message"), indexes[-1])
        send(surface)
        self.assertEqual(surface._send_sys_ex_message.call_args.args, ("E|2", 0x56))

    def test_project_snapshot_replays_unchanged_track_metadata(self):
        source = SOURCE.read_text(encoding="utf-8")
        snapshot = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_send_current_project_state"
        )
        snapshot_source = ast.get_source_segment(source, snapshot)
        self.assertIn("self._update_mixer_and_tracks(force_metadata=True)", snapshot_source)

        class Track:
            name = "1 MIDI"
            color = 0
            is_grouped = False
            has_audio_input = False
            has_audio_output = True
            clip_slots = []

            def color_has_listener(self, _):
                return True

            def name_has_listener(self, _):
                return True

        class Harness:
            _update_mixer_and_tracks = extracted_method("_update_mixer_and_tracks")

            def __init__(self):
                self.track = Track()
                self._track_list_signature = None
                self._track_level_listeners = {}
                self._return_level_listeners = {}
                self._master_level_listeners = {}
                self._last_meter_values = {}
                self._last_meter_activity_times = {}
                self.sent = []

            def song(self):
                return type("Song", (), {
                    "tracks": [self.track],
                    "return_tracks": [],
                    "master_track": Track(),
                })()

            def _format_track_name_for_display(self, name):
                return name

            def _escape_sysex_string(self, name):
                return name

            def _make_color_string(self, _):
                return "(0,0,0)"

            def _send_sys_ex_message(self, payload, manufacturer_id):
                self.sent.append((manufacturer_id, payload))

            def _send_track_input_states(self, _):
                self.sent.append((0x0C, "0"))

            def _send_group_fold_states_if_changed(self, _, force):
                self.forced_folds = force

            def _sync_track_metadata_listeners(self, subjects):
                self.subjects = subjects

            def _sync_group_fold_state_listeners(self, _):
                pass

            def _set_up_mixer_controls(self):
                pass

            def _on_color_name_changed(self):
                pass

        harness = Harness()
        harness._update_mixer_and_tracks()
        first_send = list(harness.sent)
        harness._update_mixer_and_tracks()
        self.assertEqual(harness.sent, first_send)
        harness._update_mixer_and_tracks(force_metadata=True)
        self.assertEqual(harness.sent, first_send + first_send)
        self.assertTrue(harness.forced_folds)
        self.assertEqual(len(harness.subjects), 2)
        self.assertIn((0x02, "1 MIDI"), first_send)

    def test_pcm_wave_reader_does_not_require_wave_module(self):
        imports = [
            alias.name
            for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
            if isinstance(node, ast.Import)
            for alias in node.names
        ]
        self.assertNotIn("wave", imports)

        helper_tree = ast.parse(
            SOURCE.with_name("tap_wave.py").read_text(encoding="utf-8")
        )
        helper_imports = {
            alias.name
            for node in helper_tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertNotIn("wave", helper_imports)
        self.assertNotIn("audioop", helper_imports)

        samples = struct.pack("<4h", -32768, -12, 0, 32767)
        fmt = struct.pack("<HHIIHH", 1, 1, 4000, 8000, 2, 16)
        body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
        body += b"data" + struct.pack("<I", len(samples)) + samples
        with tempfile.NamedTemporaryFile() as audio_file:
            audio_file.write(b"RIFF" + struct.pack("<I", len(body)) + body)
            audio_file.flush()
            with PCM16MonoWaveReader(audio_file.name) as reader:
                self.assertEqual(reader.getnframes(), 4)
                self.assertEqual(reader.readframes(2), samples[:4])
                self.assertEqual(reader.tell(), 2)
                self.assertEqual(reader.readframes(9), samples[4:])
                self.assertEqual(reader.readframes(1), b"")

    def test_pcm_waveform_fallback_decodes_common_pcm_widths_and_fails_closed(self):
        try:
            import audioop as audioop_module
        except ImportError:
            audioop_module = None
        samples_by_width = {
            1: bytes((128, 128, 255, 0)),
            2: struct.pack("<4h", 0, 0, 1000, -2000),
            3: b"".join(value.to_bytes(3, "little", signed=True)
                         for value in (0, 0, 100000, -200000)),
            4: struct.pack("<4i", 0, 0, 100000, -200000),
        }
        with tempfile.TemporaryDirectory() as directory:
            for sample_width, samples in samples_by_width.items():
                with self.subTest(sample_width=sample_width):
                    path = pathlib.Path(directory) / "source-{}.wav".format(sample_width)
                    with wave.open(str(path), "wb") as audio_file:
                        audio_file.setnchannels(2)
                        audio_file.setsampwidth(sample_width)
                        audio_file.setframerate(48000)
                        audio_file.writeframes(samples)
                    self.assertEqual(decode_pcm_waveform(str(path)), [0, 127])
                    if audioop_module is not None:
                        self.assertEqual(
                            decode_pcm_waveform(
                                str(path),
                                audioop_module=audioop_module,
                            ),
                            [0, 127],
                        )
                    self.assertEqual(
                        decode_pcm_waveform(str(path), cancelled=lambda: True),
                        [],
                    )

            impulse_path = pathlib.Path(directory) / "initial-impulse.wav"
            impulse = [0] * 48000
            impulse[0] = 32767
            with wave.open(str(impulse_path), "wb") as audio_file:
                audio_file.setnchannels(1)
                audio_file.setsampwidth(2)
                audio_file.setframerate(48000)
                audio_file.writeframes(struct.pack("<48000h", *impulse))
            impulse_peaks = decode_pcm_waveform(str(impulse_path))
            self.assertEqual(len(impulse_peaks), 512)
            self.assertEqual(impulse_peaks[0], 127)

            malformed_path = pathlib.Path(directory) / "malformed.wav"
            malformed_path.write_bytes(b"not a WAVE file")
            self.assertEqual(decode_pcm_waveform(str(malformed_path)), [])

    def test_pcm_waveform_fallback_decodes_extensible_pcm(self):
        samples = struct.pack("<4h", 0, 0, 1000, -2000)
        pcm_subformat = bytes((
            0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00,
            0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71,
        ))
        fmt = struct.pack(
            "<HHIIHHHHI",
            0xFFFE, 2, 48000, 192000, 4, 16, 22, 16, 3,
        ) + pcm_subformat
        body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
        body += b"data" + struct.pack("<I", len(samples)) + samples
        with tempfile.NamedTemporaryFile(suffix=".wav") as audio_file:
            audio_file.write(b"RIFF" + struct.pack("<I", len(body)) + body)
            audio_file.flush()
            self.assertEqual(decode_pcm_waveform(audio_file.name), [0, 127])

    def test_pcm_peak_matches_audioop_when_available(self):
        samples = struct.pack("<6h", -32768, -12, 0, 14, 32767, -1024)
        self.assertEqual(pcm16_peak(samples), 32768)
        self.assertEqual(pcm16_peak(b""), 0)
        with self.assertRaises(ValueError):
            pcm16_peak(b"\x01")
        try:
            import audioop
        except ImportError:
            return
        self.assertEqual(pcm16_peak(samples, audioop), pcm16_peak(samples))
        self.assertEqual(pcm16_peak(b"", audioop), 0)

    def test_missing_simpler_file_reports_unavailable_without_starting_worker(self):
        class Harness:
            _request_simpler_waveform = extracted_method("_request_simpler_waveform")
            _send_simpler_waveform_unavailable = extracted_method("_send_simpler_waveform_unavailable")

            def __init__(self):
                self._simpler_sample = None
                self._simpler_waveform_generation = 5
                self.sent = []

            def _send_binary_sys_ex_message(self, payload, manufacturer_id):
                self.sent.append((manufacturer_id, payload))

        harness = Harness()
        harness._request_simpler_waveform()
        self.assertEqual(harness.sent, [(0x41, (0x02, 5, 0x02))])

        harness._simpler_sample = type("Sample", (), {"file_path": ""})()
        harness._simpler_waveform_generation = 6
        harness._request_simpler_waveform()
        self.assertEqual(harness.sent[-1], (0x41, (0x02, 6, 0x02)))

    @unittest.skipUnless(shutil.which("afconvert"), "afconvert is available on macOS")
    def test_reader_matches_wave_for_actual_afconvert_output(self):
        with tempfile.TemporaryDirectory() as directory:
            source = str(pathlib.Path(directory) / "source.wav")
            converted = str(pathlib.Path(directory) / "converted.wav")
            with wave.open(source, "wb") as audio_file:
                audio_file.setnchannels(2)
                audio_file.setsampwidth(2)
                audio_file.setframerate(44100)
                audio_file.writeframes(struct.pack("<8h", -32768, 32767, 1000, -1000, 0, 0, 700, 700))
            import subprocess
            subprocess.run(
                [shutil.which("afconvert"), "-f", "WAVE", "-d", "LEI16@4000", "-c", "1", source, converted],
                check=True, capture_output=True,
            )
            with PCM16MonoWaveReader(converted) as reader, wave.open(converted, "rb") as standard:
                self.assertEqual(reader.getnframes(), standard.getnframes())
                self.assertEqual(reader.readframes(reader.getnframes()), standard.readframes(standard.getnframes()))

    def test_pcm_wave_reader_rejects_other_formats_and_truncation(self):
        with tempfile.NamedTemporaryFile() as audio_file:
            audio_file.write(b"RIFF\x00\x00\x00\x00WAVE")
            audio_file.flush()
            with self.assertRaises(ValueError):
                PCM16MonoWaveReader(audio_file.name)

        fmt = struct.pack("<HHIIHH", 1, 2, 4000, 16000, 4, 16)
        body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
        body += b"data" + struct.pack("<I", 4) + b"\x00\x00"
        with tempfile.NamedTemporaryFile() as audio_file:
            audio_file.write(b"RIFF" + struct.pack("<I", len(body)) + body)
            audio_file.flush()
            with self.assertRaises(ValueError):
                PCM16MonoWaveReader(audio_file.name)

        mono_fmt = struct.pack("<HHIIHH", 1, 1, 4000, 8000, 2, 16)
        truncated_body = b"WAVEfmt " + struct.pack("<I", len(mono_fmt)) + mono_fmt
        truncated_body += b"data" + struct.pack("<I", 4) + b"\x00\x00"
        with tempfile.NamedTemporaryFile() as audio_file:
            audio_file.write(b"RIFF" + struct.pack("<I", len(truncated_body) + 2) + truncated_body)
            audio_file.flush()
            with PCM16MonoWaveReader(audio_file.name) as reader:
                with self.assertRaises(EOFError):
                    reader.readframes(2)

    def test_velocity_deviation_has_a_dedicated_signed_flag(self):
        harness = NoteCodecHarness()
        flags = harness._note_record_flags(False, 10, 20, -64)
        self.assertEqual(flags & harness.NOTE_FLAG_NEGATIVE_VELOCITY_DEVIATION, 0x08)
        self.assertEqual(flags & harness.NOTE_FLAG_NEGATIVE_START, 0)

    def test_direct_note_edits_publish_authoritative_state_immediately(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("before_ids = {", source)
        self.assertIn("added_ids = [int(note.note_id)", source)
        addition = source[source.index("# add MULTIPLE notes"):source.index("# remove note (also multiple)")]
        self.assertIn("if transaction_id is not None:", addition)
        self.assertNotIn("self.send_selected_clip_notes()", addition)
        self.assertIn('self._invalidate_selected_clip("notes", immediate=True)', addition)

        modification = source[source.index("# modify MULTIPLE notes"):source.index("# markers")]
        self.assertIn('self._invalidate_selected_clip("notes", immediate=True)', modification)

        removal = source[source.index("# remove note (also multiple)"):source.index("# modify MULTIPLE notes")]
        self.assertIn('self._invalidate_selected_clip("notes", immediate=True)', removal)

        markers = source[source.index("# markers"):source.index("# visible channel and mixer status true")]
        self.assertIn('"metadata", "audio", immediate=True', markers)

    def test_completed_clip_edit_paths_bypass_the_scheduler_tick(self):
        source = SOURCE.read_text(encoding="utf-8")
        for method_name in (
            "_flin_rebuild_clip",
            "_replace_rhythm_generator_lane",
            "_refresh_visible_mutator_clip",
            "_apply_decoupled_note_loop",
            "_apply_decoupled_automation_length",
            "_duplicate_loop",
            "_multiply_loop_by_two",
        ):
            method = next(
                node for node in tap_class_node().body
                if isinstance(node, ast.FunctionDef) and node.name == method_name
            )
            method_source = ast.get_source_segment(source, method)
            self.assertIn("immediate=True", method_source, method_name)

    def test_native_note_duplicate_preserves_live_owned_expression(self):
        expression = object()
        note = type("Note", (), {
            "note_id": 0x12345,
            "start_time": 1.0,
            "expression": expression,
        })()

        class Clip:
            is_midi_clip = True
            start_time = 0.0
            start_marker = 0.0
            loop_start = 0.0
            loop_end = 4.0
            end_marker = 4.0
            length = 4.0

            def __init__(self):
                self.notes = [note]

            def get_notes_by_id(self, note_ids):
                return tuple(item for item in self.notes if item.note_id in note_ids)

            def get_notes_extended(self, _pitch, _pitch_span, start, span):
                end = start + span
                return tuple(item for item in self.notes if start <= item.start_time < end)

            def get_all_notes_extended(self):
                return tuple(self.notes)

            def duplicate_notes_by_id(self, note_ids, destination_time):
                earliest = min(item.start_time for item in self.notes if item.note_id in note_ids)
                added = []
                for source in [item for item in self.notes if item.note_id in note_ids]:
                    clone = type("Note", (), {
                        "note_id": source.note_id + 1_000_000,
                        "start_time": destination_time + source.start_time - earliest,
                        "expression": source.expression,
                    })()
                    self.notes.append(clone)
                    added.append(clone.note_id)
                return tuple(added)

        clip = Clip()
        harness = NoteTransferHarness(clip)
        harness._handle_note_transfer_command(
            note_transfer_message("duplicate", 7, 3000, [note.note_id])
        )

        self.assertEqual(harness.results, [(7, True, 0, [note.note_id + 1_000_000])])
        self.assertEqual(clip.notes[-1].start_time, 3.0)
        self.assertIs(clip.notes[-1].expression, expression)

        handler_source = ast.get_source_segment(
            SOURCE.read_text(encoding="utf-8"),
            next(
                node for node in tap_class_node().body
                if isinstance(node, ast.FunctionDef) and node.name == "_handle_note_transfer_command"
            ),
        )
        self.assertNotIn("get_all_notes_extended", handler_source)

    def test_loop_multiply_stretches_existing_notes_and_preserves_expression(self):
        expression = object()
        inside = type("Note", (), {
            "note_id": 101,
            "start_time": 1.0,
            "duration": 0.5,
            "expression": expression,
        })()
        outside = type("Note", (), {
            "note_id": 202,
            "start_time": 5.0,
            "duration": 0.25,
            "expression": expression,
        })()

        class Clip:
            is_midi_clip = True
            start_time = 0.0
            start_marker = 0.0
            loop_start = 0.0
            loop_end = 4.0
            end_marker = 4.0
            length = 6.0

            def get_notes_extended(self, *_args):
                return [inside, outside]

            def apply_note_modifications(self, notes):
                self.applied = tuple(notes)

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        track = type("Track", (), {"clip_slots": [slot]})()

        class Harness:
            clip_length_trick = 110.0
            _multiply_loop_by_two = extracted_method("_multiply_loop_by_two")

            def __init__(self):
                self.stretched_automation = None
                self.sent_metadata = False
                self.sent_notes = False

            def song(self):
                return type("Song", (), {"tracks": [track]})()

            def _decoupled_automation_info(self, _clip):
                return None

            def _stretch_clip_automation(self, _clip, source_start, source_length, target_length, **kwargs):
                self.stretched_automation = (
                    source_start,
                    source_length,
                    target_length,
                    kwargs.get("source_decoupled_info"),
                    kwargs.get("target_decoupled_info"),
                )

            def _begin_selected_clip_update_batch(self):
                pass

            def _end_selected_clip_update_batch(self):
                pass

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _debug_log(self, message):
                raise AssertionError(message)

            def _invalidate_selected_clip(self, *fields, **options):
                self.sent_metadata = "metadata" in fields
                self.sent_notes = "notes" in fields
                self.immediate = options.get("immediate", False)

        harness = Harness()
        harness._multiply_loop_by_two(0, 0)

        self.assertEqual((inside.start_time, inside.duration), (2.0, 1.0))
        self.assertEqual((outside.start_time, outside.duration), (5.0, 0.25))
        self.assertEqual(clip.loop_end, 8.0)
        self.assertEqual(clip.end_marker, 8.0)
        self.assertEqual(clip.applied, (inside, outside))
        self.assertIs(inside.expression, expression)
        self.assertEqual(harness.stretched_automation, (0.0, 4.0, 8.0, None, None))
        self.assertTrue(harness.sent_metadata)
        self.assertTrue(harness.sent_notes)
        self.assertTrue(harness.immediate)

    def test_native_duplicate_loop_invalidates_authored_cache_and_publishes_new_length(self):
        class Clip:
            def __init__(self):
                self.loop_end = 4.0
                self.duplicate_count = 0

            def duplicate_loop(self):
                self.loop_end *= 2.0
                self.duplicate_count += 1

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        track = type("Track", (), {"clip_slots": [slot]})()

        class Harness:
            _duplicate_loop = extracted_method("_duplicate_loop")

            def __init__(self):
                self.cleared = False
                self.sent_metadata = False
                self.sent_notes = False

            def song(self):
                return type("Song", (), {"tracks": [track]})()

            def _decoupled_automation_info(self, _clip):
                return None

            def _clear_authored_automation_steps_for_clip(self, _clip):
                self.cleared = True

            def _begin_selected_clip_update_batch(self):
                pass

            def _end_selected_clip_update_batch(self):
                pass

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _invalidate_selected_clip(self, *fields, **options):
                self.sent_metadata = "metadata" in fields
                self.sent_notes = "notes" in fields
                self.immediate = options.get("immediate", False)

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        harness._duplicate_loop(0, 0)

        self.assertEqual(clip.loop_end, 8.0)
        self.assertEqual(clip.duplicate_count, 1)
        self.assertTrue(harness.cleared)
        self.assertTrue(harness.sent_metadata)
        self.assertTrue(harness.sent_notes)
        self.assertTrue(harness.immediate)

    def test_decoupled_duplicate_doubles_only_the_logical_note_loop(self):
        previous_info = {
            "note_start": 0.0,
            "note_length": 4.0,
            "physical_length": 16.0,
            "physical_end": 16.0,
            "automation_lengths": {"filter": 16.0},
        }
        doubled_info = dict(previous_info, note_length=8.0, note_end=8.0)

        class Clip:
            loop_start = 0.0
            loop_end = 16.0
            start_marker = 0.0
            end_marker = 16.0

        clip = Clip()

        class Harness:
            _double_decoupled_loop = extracted_method("_double_decoupled_loop")

            def _decoupled_info_with_doubled_note_length(self, _clip, _info):
                return doubled_info

            def _save_decoupled_automation_info_to_name(self, _clip, info):
                self.saved = info

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        result = harness._double_decoupled_loop(clip, previous_info)

        self.assertEqual(result, doubled_info)
        self.assertEqual(harness.saved, doubled_info)
        self.assertEqual((clip.loop_start, clip.loop_end), (0.0, 16.0))
        self.assertEqual((clip.start_marker, clip.end_marker), (0.0, 16.0))

    def test_decoupled_duplicate_grows_shared_loop_when_automation_is_shorter(self):
        notes = [
            type("Note", (), {"note_id": 11, "start_time": 1.0})(),
            type("Note", (), {"note_id": 12, "start_time": 6.0})(),
        ]
        previous_info = {
            "note_start": 0.0,
            "note_length": 8.0,
            "physical_length": 8.0,
            "physical_end": 8.0,
            "automation_lengths": {"filter": 4.0},
        }
        doubled_info = {
            "note_start": 0.0,
            "note_length": 16.0,
            "note_end": 16.0,
            "physical_length": 16.0,
            "physical_end": 16.0,
            "automation_lengths": {"filter": 4.0},
        }

        class Clip:
            loop_start = 0.0
            loop_end = 8.0
            start_marker = 0.0
            end_marker = 8.0

            def get_notes_extended(self, *_args):
                return notes

            def duplicate_notes_by_id(self, note_ids, destination_time):
                self.duplicated = (tuple(note_ids), destination_time)
                return (21, 22)

        clip = Clip()

        class Harness:
            _double_decoupled_loop = extracted_method("_double_decoupled_loop")
            _expand_decoupled_notes_for_duplicate = extracted_method(
                "_expand_decoupled_notes_for_duplicate"
            )

            def _decoupled_info_with_doubled_note_length(self, _clip, _info):
                return doubled_info

            def _rewrite_all_decoupled_automation_envelopes(self, _clip, info):
                self.rewritten = info

            def _save_decoupled_automation_info_to_name(self, _clip, info):
                self.saved = info

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        result = harness._double_decoupled_loop(clip, previous_info)

        self.assertEqual(result, doubled_info)
        self.assertEqual(clip.duplicated, ((11, 12), 9.0))
        self.assertEqual((clip.loop_start, clip.loop_end), (0.0, 16.0))
        self.assertEqual((clip.start_marker, clip.end_marker), (0.0, 16.0))
        self.assertEqual(harness.rewritten, doubled_info)
        self.assertEqual(harness.saved, doubled_info)

    def test_decoupled_duplicate_math_keeps_short_automation_length(self):
        previous_info = {
            "note_start": 0.0,
            "note_length": 8.0,
            "physical_length": 8.0,
            "physical_end": 8.0,
            "automation_lengths": {"filter": 4.0},
        }

        class Harness:
            _decoupled_info_with_doubled_note_length = extracted_method(
                "_decoupled_info_with_doubled_note_length"
            )

            def _clip_automation_parameters(self, _clip, _info):
                return ()

            def _decoupled_automation_max_physical_length(self, _clip, _note_length):
                return 64.0

            def _decoupled_physical_length(self, note_length, automation_lengths, _maximum):
                self.length_inputs = (note_length, tuple(automation_lengths))
                return 16.0

        harness = Harness()
        result = harness._decoupled_info_with_doubled_note_length(
            object(),
            previous_info
        )

        self.assertEqual(result["note_length"], 16.0)
        self.assertEqual(result["automation_lengths"], {"filter": 4.0})
        self.assertEqual(result["physical_length"], 16.0)
        self.assertEqual(harness.length_inputs, (16.0, (4.0,)))

    def test_shared_loop_lcm_handles_automation_shorter_than_notes(self):
        class Harness:
            _decoupled_physical_length = extracted_method(
                "_decoupled_physical_length"
            )

        harness = Harness()
        self.assertEqual(harness._decoupled_physical_length(8.0, (4.0,), 64.0), 8.0)
        self.assertEqual(harness._decoupled_physical_length(16.0, (4.0,), 64.0), 16.0)
        self.assertEqual(harness._decoupled_physical_length(16.0, (8.0,), 64.0), 16.0)

    def test_shared_loop_lcm_handles_three_quarters_and_one_and_a_half(self):
        class Harness:
            _decoupled_physical_length = extracted_method(
                "_decoupled_physical_length"
            )

        harness = Harness()
        # Four-bar notes in 4/4: both 3/4 (12 beats) and 1.5x (24 beats)
        # require a 48-beat shared loop; stretching all lengths needs 96.
        self.assertEqual(harness._decoupled_physical_length(16.0, (12.0,), 256.0), 48.0)
        self.assertEqual(harness._decoupled_physical_length(16.0, (24.0,), 256.0), 48.0)
        self.assertEqual(harness._decoupled_physical_length(32.0, (24.0,), 256.0), 96.0)
        self.assertEqual(harness._decoupled_physical_length(32.0, (48.0,), 256.0), 96.0)

    def test_shared_loop_limit_refuses_inexact_clamping(self):
        class Harness:
            _decoupled_physical_length = extracted_method(
                "_decoupled_physical_length"
            )

        # The exact LCM is 384 beats. Returning the 256-beat cap would not be
        # a shared loop and would silently corrupt the decoupled ratios.
        self.assertIsNone(
            Harness()._decoupled_physical_length(128.0, (192.0,), 256.0)
        )

    def test_decoupled_shared_loop_cap_is_sixty_four_bars(self):
        assignment = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "DECOUPLED_AUTOMATION_MAX_PHYSICAL_BARS"
                for target in node.targets
            )
        )
        self.assertEqual(ast.literal_eval(assignment.value), 64)

    def test_decoupled_long_press_stretches_notes_automation_and_live_loop(self):
        expression = object()
        first_copy = type("Note", (), {
            "note_id": 101,
            "start_time": 1.0,
            "duration": 0.5,
            "expression": expression,
        })()
        second_copy = type("Note", (), {
            "note_id": 202,
            "start_time": 5.0,
            "duration": 0.5,
            "expression": expression,
        })()
        third_copy = type("Note", (), {
            "note_id": 303,
            "start_time": 9.0,
            "duration": 0.5,
            "expression": expression,
        })()
        previous_info = {
            "note_start": 0.0,
            "note_length": 4.0,
            "physical_length": 16.0,
            "physical_end": 16.0,
            "automation_lengths": {"filter": 16.0},
        }
        doubled_info = {
            "note_start": 0.0,
            "note_length": 8.0,
            "note_end": 8.0,
            "physical_length": 32.0,
            "physical_end": 32.0,
            "automation_lengths": {"filter": 32.0},
        }

        class Clip:
            is_midi_clip = True
            start_time = 0.0
            start_marker = 0.0
            loop_start = 0.0
            length = 16.0

            def __init__(self):
                self._loop_end = 16.0
                self._end_marker = 16.0

            @property
            def loop_end(self):
                return self._loop_end

            @loop_end.setter
            def loop_end(self, value):
                if value > self._end_marker:
                    raise AssertionError("loop_end was extended before end_marker")
                self._loop_end = value

            @property
            def end_marker(self):
                return self._end_marker

            @end_marker.setter
            def end_marker(self, value):
                self._end_marker = value

            def get_notes_extended(self, *_args):
                return [first_copy, second_copy, third_copy]

            def apply_note_modifications(self, notes):
                self.applied = tuple(notes)

        clip = Clip()
        slot = type("Slot", (), {"has_clip": True, "clip": clip})()
        track = type("Track", (), {"clip_slots": [slot]})()

        class Harness:
            clip_length_trick = 110.0
            _multiply_loop_by_two = extracted_method("_multiply_loop_by_two")

            def __init__(self):
                self.stretched_automation = None

            def song(self):
                return type("Song", (), {"tracks": [track]})()

            def _decoupled_automation_info(self, _clip):
                return previous_info

            def _decoupled_info_with_stretched_lengths(self, _clip, _info, factor):
                self.asserted_factor = factor
                return doubled_info

            def _stretch_clip_automation(self, _clip, source_start, source_length, target_length, **kwargs):
                self.stretched_automation = (
                    source_start,
                    source_length,
                    target_length,
                    kwargs.get("source_decoupled_info"),
                    kwargs.get("target_decoupled_info"),
                )

            def _save_decoupled_automation_info_to_name(self, _clip, info):
                self.saved = info

            def _begin_selected_clip_update_batch(self):
                pass

            def _end_selected_clip_update_batch(self):
                pass

            def _begin_undo_step(self):
                return True

            def _end_undo_step(self, _started):
                pass

            def _invalidate_selected_clip(self, *fields, **options):
                self.sent_metadata = "metadata" in fields
                self.sent_notes = "notes" in fields
                self.immediate = options.get("immediate", False)

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        harness._multiply_loop_by_two(0, 0)

        self.assertEqual((first_copy.start_time, first_copy.duration), (2.0, 1.0))
        self.assertEqual((second_copy.start_time, second_copy.duration), (10.0, 1.0))
        self.assertEqual((third_copy.start_time, third_copy.duration), (18.0, 1.0))
        self.assertEqual(clip.applied, (first_copy, second_copy, third_copy))
        self.assertIs(first_copy.expression, expression)
        self.assertEqual(harness.asserted_factor, 2.0)
        self.assertEqual(harness.saved["note_length"], 8.0)
        self.assertEqual(harness.saved["automation_lengths"], {"filter": 32.0})
        self.assertEqual(harness.saved["physical_length"], 32.0)
        self.assertEqual((clip.loop_start, clip.loop_end), (0.0, 32.0))
        self.assertEqual((clip.start_marker, clip.end_marker), (0.0, 32.0))
        self.assertEqual(
            harness.stretched_automation,
            (0.0, 16.0, 32.0, previous_info, doubled_info)
        )
        self.assertTrue(harness.immediate)
        self.assertTrue(harness.sent_metadata)
        self.assertTrue(harness.sent_notes)

    def test_decoupled_stretch_doubles_each_logical_and_physical_length(self):
        previous_info = {
            "note_start": 2.0,
            "note_length": 3.0,
            "physical_length": 12.0,
            "physical_end": 14.0,
            "automation_lengths": {"filter": 4.0, "send": 6.0},
        }

        class Harness:
            _decoupled_info_with_stretched_lengths = extracted_method(
                "_decoupled_info_with_stretched_lengths"
            )

            def _decoupled_automation_max_physical_length(self, _clip, _note_length):
                return 96.0

            def _decoupled_physical_length(self, note_length, automation_lengths, _maximum):
                self.received_lengths = (note_length, tuple(sorted(automation_lengths)))
                return 24.0

        harness = Harness()
        result = harness._decoupled_info_with_stretched_lengths(object(), previous_info, 2.0)

        self.assertEqual(result["note_start"], 2.0)
        self.assertEqual(result["note_length"], 6.0)
        self.assertEqual(result["automation_lengths"], {"filter": 8.0, "send": 12.0})
        self.assertEqual(result["physical_length"], 24.0)
        self.assertEqual(result["physical_end"], 26.0)
        self.assertEqual(harness.received_lengths, (6.0, (8.0, 12.0)))

    def test_decoupled_stretch_preserves_fractional_loop_ratios(self):
        class Harness:
            _decoupled_info_with_stretched_lengths = extracted_method(
                "_decoupled_info_with_stretched_lengths"
            )
            _decoupled_physical_length = extracted_method(
                "_decoupled_physical_length"
            )

            def _decoupled_automation_max_physical_length(self, _clip, _note_length):
                return 256.0

        harness = Harness()
        for automation_length in (12.0, 24.0):
            source = {
                "note_start": 0.0,
                "note_length": 16.0,
                "physical_length": 48.0,
                "physical_end": 48.0,
                "automation_lengths": {"filter": automation_length},
            }
            result = harness._decoupled_info_with_stretched_lengths(
                object(), source, 2.0
            )
            self.assertIsNotNone(result)
            self.assertEqual(result["note_length"], 32.0)
            self.assertEqual(
                result["automation_lengths"],
                {"filter": automation_length * 2.0}
            )
            self.assertEqual(result["physical_length"], 96.0)

    def test_automation_stretch_scales_time_duration_and_preserves_identity(self):
        class Harness:
            _scaled_automation_steps = extracted_method("_scaled_automation_steps")

            def _automation_sorted_steps(self, steps):
                return tuple(sorted(steps, key=lambda step: step[0]))

            def _automation_step_tuple(self, step, _index):
                return step

        steps = (
            (2.5, 0.25, 0.2, -0.4, 41, 7),
            (4.0, 0.5, 0.8, 0.6, 42, 8),
        )
        result = Harness()._scaled_automation_steps(steps, 2.0, 2.0)

        self.assertEqual(result, (
            (3.0, 0.5, 0.2, -0.4, 41, 7),
            (6.0, 1.0, 0.8, 0.6, 42, 8),
        ))

        exact_steps = (
            (2.5, 0.25, 0.2, 0.0, 41, 7, True, 0.12, 0.34, 0.78, 0.91),
            (4.0, 0.5, 0.8, 0.0, 42, 8, True, 0.5, 0.5, 0.5, 0.5),
        )
        self.assertEqual(
            Harness()._scaled_automation_steps(exact_steps, 2.0, 2.0),
            (
                (3.0, 0.5, 0.2, 0.0, 41, 7, True, 0.12, 0.34, 0.78, 0.91),
                (6.0, 1.0, 0.8, 0.0, 42, 8, True, 0.5, 0.5, 0.5, 0.5),
            )
        )

    def test_track_input_state_codes_include_audio_arm_state(self):
        class Harness:
            _track_input_state_codes = extracted_method("_track_input_state_codes")

        def track(has_audio, armed, grouped=False, group=False):
            slots = [type("Slot", (), {"is_group_slot": group})()]
            return type("Track", (), {
                "has_audio_input": has_audio,
                "arm": armed,
                "is_grouped": grouped,
                "clip_slots": slots,
            })()

        states = Harness()._track_input_state_codes([
            track(False, False),
            track(True, False),
            track(True, True),
            track(True, True, grouped=True),
            track(False, False, group=True),
        ])
        self.assertEqual(states, ["0", "1", "5", "6", "2"])

    def test_cut_paste_moves_original_note_ids_and_expression(self):
        expression = object()
        notes = [
            type("Note", (), {"note_id": 11, "start_time": 1.0, "expression": expression})(),
            type("Note", (), {"note_id": 22, "start_time": 1.5, "expression": expression})(),
        ]

        class Clip:
            is_midi_clip = True
            start_time = 0.0
            start_marker = 0.0
            loop_start = 0.0
            loop_end = 8.0
            end_marker = 8.0
            length = 8.0

            def get_notes_by_id(self, note_ids):
                return tuple(item for item in notes if item.note_id in note_ids)

            def get_notes_extended(self, *_args):
                return tuple(notes)

            def apply_note_modifications(self, modified):
                self.applied = tuple(modified)

        clip = Clip()
        harness = NoteTransferHarness(clip)
        harness._handle_note_transfer_command(
            note_transfer_message("move", 8, 4000, [11, 22])
        )

        self.assertEqual(harness.results, [(8, True, 0, [11, 22])])
        self.assertEqual([item.start_time for item in clip.applied], [4.0, 4.5])
        self.assertTrue(all(item.expression is expression for item in clip.applied))

    def test_groove_mutations_are_chunk_capable(self):
        harness = SysExHarness()
        harness.handle_sysex([0xF0, 0x60, ord("$"), 1, 2, 0xF7])
        harness.handle_sysex([0xF0, 0x60, ord("_"), 3, 0xF7])
        self.assertEqual(harness.received, [[0xF0, 0x60, 1, 2, 3, 0xF7]])

    def test_scene_metadata_feature_has_no_protocol_or_per_scene_listeners(self):
        source = SOURCE.read_text(encoding="utf-8")
        for removed_name in (
            "_scene_metadata_listener_bindings",
            "_sync_scene_metadata_listeners",
            "_send_scene_metadata_snapshot",
            "_send_scene_metadata_record",
            "_handle_scene_edit",
            "_send_scene_edit_result",
        ):
            self.assertNotIn(removed_name, source)
        transfer_source = ast.get_source_segment(
            source,
            next(
                node for node in tap_class_node().body
                if isinstance(node, ast.FunctionDef) and node.name == "_handle_note_transfer_command"
            ),
        )
        self.assertNotIn("scene_metadata", transfer_source)

    def test_empty_triggered_slots_use_a_distinct_non_clip_state(self):
        method = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_clip_slot_state_and_color"
        )
        method_source = ast.get_source_segment(SOURCE.read_text(encoding="utf-8"), method)
        self.assertIn("state = 4 if clip_slot.has_clip else 6", method_source)

    def test_stop_all_button_calls_song_directly_and_clears_runtime_actions(self):
        class Song:
            def __init__(self):
                self.stop_count = 0

            def stop_all_clips(self):
                self.stop_count += 1

        class Harness:
            _stop_all_clips_value = extracted_method("_stop_all_clips_value")

            def __init__(self):
                self._song = Song()
                self._active_follow_actions = {("clip", 0, 0): object()}
                self._handled_follow_action_launches = {("clip", 0, 0)}
                self.follow_action_updates = 0

            def song(self):
                return self._song

            def _send_follow_action_state(self):
                self.follow_action_updates += 1

        harness = Harness()
        harness._stop_all_clips_value(0)
        self.assertEqual(harness._song.stop_count, 0)

        harness._stop_all_clips_value(100)
        self.assertEqual(harness._song.stop_count, 1)
        self.assertEqual(harness._active_follow_actions, {})
        self.assertEqual(harness._handled_follow_action_launches, set())
        self.assertEqual(harness.follow_action_updates, 1)

    def test_track_playback_listener_refreshes_clip_state_without_per_slot_playing_listeners(self):
        class Harness:
            _make_track_playing_slot_listener = extracted_method(
                "_make_track_playing_slot_listener"
            )

            def __init__(self):
                self.refreshed = []

            def _on_clip_playing_status_changed(self, track):
                self.refreshed.append(track)

        harness = Harness()
        track = object()
        harness._make_track_playing_slot_listener(track)()
        self.assertEqual(harness.refreshed, [track])

        register_method = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_register_clip_listeners"
        )
        register_source = ast.get_source_segment(
            SOURCE.read_text(encoding="utf-8"), register_method
        )
        self.assertIn("add_playing_slot_index_listener", register_source)
        self.assertNotIn("_make_clip_playing_listener", register_source)

    def test_dormant_groove_feature_does_not_add_project_or_topology_traffic(self):
        for method_name in ("_send_current_project_state", "_on_follow_action_topology_changed"):
            method = next(
                node for node in tap_class_node().body
                if isinstance(node, ast.FunctionDef) and node.name == method_name
            )
            calls = [
                child.func.attr
                for child in ast.walk(method)
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
            ]
            self.assertNotIn("_sync_groove_pool_listeners", calls)
            self.assertNotIn("_send_groove_pool_state", calls)

    def test_slot_delta_batch_rebuilds_each_track_cache_once(self):
        class Harness:
            _flush_clip_slot_deltas = extracted_method("_flush_clip_slot_deltas")

            def __init__(self):
                self.track = type("Track", (), {})()
                self.slots = [object(), object()]
                self.track.clip_slots = self.slots
                self._song = type("Song", (), {"tracks": [self.track]})()
                self._pending_clip_slot_deltas = {
                    (0, 0): (self.track, self.slots[0]),
                    (0, 1): (self.track, self.slots[1]),
                }
                self._clip_slot_delta_scheduled = True
                self.old_clips_array = ["old"]
                self.cache_rebuilds = 0
                self.sent = []

            def song(self):
                return self._song

            def _clip_slot_state_and_color(self, _track, _slot):
                return (1, 0)

            def _to_3_7bit_magnitude(self, value):
                return [0, 0, value]

            def _send_midi(self, message):
                self.sent.append(message)

            def _send_tap_midi(self, message):
                self._send_midi(message)

            def _clip_slots_string_for_track(self, _track):
                self.cache_rebuilds += 1
                return "rebuilt"

        harness = Harness()
        harness._flush_clip_slot_deltas()
        self.assertEqual(len(harness.sent), 2)
        self.assertEqual(harness.cache_rebuilds, 1)
        self.assertEqual(harness.old_clips_array, ["rebuilt"])

    def test_scene_launch_does_not_scan_every_clip_slot(self):
        class IndexOnlySlots:
            def __init__(self):
                self.values = [object() for _ in range(6)]

            def __len__(self):
                return len(self.values)

            def __getitem__(self, index):
                return self.values[index]

            def __iter__(self):
                raise AssertionError("scene launch must not enumerate every slot")

        class Scene:
            def __init__(self):
                self.did_fire = False

            def fire(self):
                self.did_fire = True

        class Harness:
            _fire_scene = extracted_method("_fire_scene")

            def __init__(self):
                self.scene = Scene()
                self.track = type("Track", (), {"playing_slot_index": 2, "clip_slots": IndexOnlySlots()})()
                self._song = type("Song", (), {"scenes": [self.scene] * 6, "tracks": [self.track]})()
                self.queued = []
                self._handled_follow_action_launches = set()

            def song(self):
                return self._song

            def schedule_message(self, _delay, callback):
                callback()

            def _queue_clip_slot_delta(self, _track, scene_index, _slot):
                self.queued.append(scene_index)

            def _follow_action_key(self, *_args):
                return ("scene", 5)

            def _activate_follow_action_for_scene(self, _scene_index):
                pass

        harness = Harness()
        harness._fire_scene(5)
        self.assertTrue(harness.scene.did_fire)
        self.assertEqual(set(harness.queued), {2, 5})

    def test_ordinary_clip_add_skips_global_follow_action_rescan(self):
        class Harness:
            FOLLOW_ACTION_NAME_MARKER_RE = re.compile(r"\s*\[TapFA:v1\|([^\]]*)\]")
            _on_clip_has_clip_changed = extracted_method("_on_clip_has_clip_changed")

            def __init__(self, clip_name):
                self.track = object()
                clip = type("Clip", (), {"name": clip_name})()
                self.slot = type("Slot", (), {"has_clip": True, "clip": clip})()
                self._follow_action_rules = {}
                self.rescans = 0

            def _get_track_index(self, _track):
                return 0

            def _follow_action_key(self, *_args):
                return ("clip", 0, 0)

            def _sync_follow_action_name_listeners(self):
                self.rescans += 1

            def _load_follow_actions_from_names(self):
                self.rescans += 1

            def _sync_follow_action_runtime_listeners(self):
                self.rescans += 1

            def _refresh_parameter_metadata_on_automation_change(self):
                pass

            def _queue_clip_slot_delta(self, *_args):
                pass

            def _sync_clip_color_listeners_for_track(self, _track):
                pass

            def _set_up_notes_playing(self, _value):
                pass

        ordinary = Harness("Plain clip")
        ordinary._on_clip_has_clip_changed(ordinary.track, 0, ordinary.slot)
        self.assertEqual(ordinary.rescans, 0)

        marked = Harness("Clip [TapFA:v1|1|100|next||none|]")
        marked._on_clip_has_clip_changed(marked.track, 0, marked.slot)
        self.assertEqual(marked.rescans, 3)

    def test_highlighted_clip_replacement_rebinds_immediately_once(self):
        class Slot:
            def __init__(self, clip):
                self.clip = clip
                self.listener = None

            @property
            def has_clip(self):
                return self.clip is not None

            def has_clip_has_listener(self, listener):
                return self.listener == listener

            def add_has_clip_listener(self, listener):
                self.listener = listener

            def remove_has_clip_listener(self, listener):
                if self.listener == listener:
                    self.listener = None

        class Harness:
            FOLLOW_ACTION_NAME_MARKER_RE = re.compile(r"\s*\[TapFA:v1\|([^\]]*)\]")
            _on_clip_has_clip_changed = extracted_method("_on_clip_has_clip_changed")
            _rebind_highlighted_step_seq = extracted_method(
                "_rebind_highlighted_step_seq"
            )
            on_highlighted_slot_changed = extracted_method("on_highlighted_slot_changed")

            def __init__(self):
                self.track = object()
                self.slot = Slot(type("Clip", (), {"name": "Replacement"})())
                self._song = type("Song", (), {
                    "view": type("View", (), {"highlighted_clip_slot": self.slot})()
                })()
                self.seq_status = True
                self.last_selected_clip_slot = self.slot
                self._step_seq_listener_clip = None
                self._follow_action_rules = {}
                self.started = 0

            def song(self):
                return self._song

            def _get_track_index(self, _track):
                return 0

            def _follow_action_key(self, *_args):
                return ("clip", 0, 0)

            def _sync_follow_action_name_listeners(self):
                pass

            def _load_follow_actions_from_names(self):
                pass

            def _sync_follow_action_runtime_listeners(self):
                pass

            def _refresh_parameter_metadata_on_automation_change(self):
                pass

            def _queue_clip_slot_delta(self, *_args):
                pass

            def _sync_clip_color_listeners_for_track(self, _track):
                pass

            def _set_up_notes_playing(self, _value):
                pass

            def start_step_seq(self):
                self.started += 1
                self.last_selected_clip_slot = self.slot
                self._step_seq_listener_clip = self.slot.clip

            def _debug_log(self, message):
                raise AssertionError(message)

        harness = Harness()
        harness.slot.listener = harness.on_highlighted_slot_changed
        # The authoritative slot listener and the empty-slot listener can both
        # observe a transition; they must produce one rebind/snapshot boundary.
        harness._on_clip_has_clip_changed(harness.track, 0, harness.slot)
        harness.on_highlighted_slot_changed()
        self.assertEqual(harness.started, 1)

    def test_playing_status_does_not_scan_slots_without_follow_rules(self):
        class NoIterationSlots:
            def __iter__(self):
                raise AssertionError("idle follow actions must not scan clip slots")

        class Harness:
            _activate_follow_actions_for_playing_clips = extracted_method("_activate_follow_actions_for_playing_clips")

            def __init__(self):
                self._follow_action_rules = {}
                track = type("Track", (), {"clip_slots": NoIterationSlots()})()
                self._song = type("Song", (), {"tracks": [track]})()

            def song(self):
                return self._song

        Harness()._activate_follow_actions_for_playing_clips()

    def test_playing_status_checks_only_clip_slots_with_follow_rules(self):
        class ForbiddenSlot:
            @property
            def has_clip(self):
                raise AssertionError("unrelated clip slot was inspected")

        class TargetSlot:
            has_clip = True
            is_playing = True

        class IndexOnlySlots:
            def __len__(self):
                return 128

            def __getitem__(self, index):
                return TargetSlot() if index == 73 else ForbiddenSlot()

            def __iter__(self):
                raise AssertionError("clip slots must not be enumerated")

        class Harness:
            _activate_follow_actions_for_playing_clips = extracted_method(
                "_activate_follow_actions_for_playing_clips"
            )

            def __init__(self):
                self._follow_action_rules = {("clip", 0, 73): {}}
                self._active_follow_actions = {}
                track = type("Track", (), {"clip_slots": IndexOnlySlots()})()
                self._song = type("Song", (), {"tracks": [track]})()
                self.activated = []

            def song(self):
                return self._song

            def _clear_finished_follow_action_launches(self):
                pass

            def _activate_follow_action_for_clip(self, track_index, scene_index, clip_slot):
                self.activated.append((track_index, scene_index, clip_slot.is_playing))

        harness = Harness()
        harness._activate_follow_actions_for_playing_clips()
        self.assertEqual(harness.activated, [(0, 73, True)])

    def test_automation_restore_only_targets_new_overrides_inside_the_edit(self):
        class Parameter:
            def re_enable_automation(self):
                events.append("parameter")

        class Song:
            def re_enable_automation(self):
                events.append("song")

        class Harness(AutomationRestoreSupport):
            _finish_automation_write = extracted_method("_finish_automation_write")

            def song(self):
                return song

            def _send_re_enable_automation_enabled(self, force=False):
                events.append(("feedback", force))

            def schedule_message(self, ticks, callback):
                events.append(("retry", ticks))

            def _debug_log(self, message):
                raise AssertionError(message)

        song = Song()
        parameter = Parameter()
        harness = Harness()
        for start, finish, restore in (
                ((1, False), (1, False), False),  # Ordinary active edit
                ((1, False), (1, True), True),    # Button lit during the edit
                ((1, True), (1, True), False),    # Another control was overridden
                ((1, True), (2, True), True),     # Only restore this target
                ((1, False), (2, True), True),
                ((0, False), (2, True), True),    # First envelope
                ((2, True), (2, True), False),    # Existing manual override
                ((1, False), (0, True), False),   # Last point removed
                ((0, False), (0, False), False)):
            with self.subTest(start=start, finish=finish):
                events = []
                parameter.automation_state, song.re_enable_automation_enabled = start
                before = harness._automation_write_state(parameter)
                parameter.automation_state, song.re_enable_automation_enabled = finish
                harness._finish_automation_write(parameter, before)
                self.assertEqual(events, (["parameter"] if restore else []) + [
                    ("feedback", True)
                ])

        # A real gesture on the target wins over the editor, including
        # when a different dial is mapped to the same parameter.
        song.re_enable_automation_enabled = True
        parameter.automation_state = 2
        events = []
        harness._active_high_resolution_gestures = {3}
        harness._current_connected_parameter_for_control = lambda index: parameter
        harness._restore_written_automation(parameter, (1, False))
        harness._active_high_resolution_gestures = set()
        harness._active_mixer_control_gestures = {(1, 4): (parameter, True)}
        harness._restore_written_automation(parameter, (1, False))
        self.assertEqual(events, [])
        harness._active_mixer_control_gestures = {(1, 4): (Parameter(), True)}
        harness._restore_written_automation(parameter, (1, False))
        self.assertEqual(events, ["parameter"])

    def test_old_exact_write_cleanup_cannot_restore_during_next_edit(self):
        class Harness(AutomationRestoreSupport):
            _close_exact_automation_write_attempt = extracted_method(
                "_close_exact_automation_write_attempt"
            )
            _complete_exact_automation_full_write = extracted_method(
                "_complete_exact_automation_full_write"
            )

            def song(self):
                return song

            def _end_undo_step(self, started):
                events.append("end")

            def _debug_log(self, message):
                events.append("error")

        class Parameter:
            automation_state = 2

            def re_enable_automation(self):
                events.append("target")
                raise RuntimeError("Live refused restore")

        song = type("Song", (), {"re_enable_automation_enabled": True})()
        events = []
        harness = Harness()
        parameter = Parameter()
        state = {
            "context": {"device_param": parameter},
            "automation_before": (1, False),
            "undo_step_attempted": True,
            "undo_step_started": True,
        }
        harness._close_exact_automation_write_attempt(state)
        self.assertEqual(events, ["target", "error", "end"])
        # A new clear exposes state 0, then a real manual gesture sets 2.
        # No completion or cleanup of the first write may touch either.
        parameter.automation_state = 0
        harness._complete_exact_automation_full_write(state)
        parameter.automation_state = 2
        harness._close_exact_automation_write_attempt(state)
        self.assertEqual(events, ["target", "error", "end"])

    def test_groove_edit_has_capability_rollback_and_listener_symmetry(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("def _remove_groove_listeners", source)
        self.assertIn("self._remove_groove_listener_bindings(self._groove_pool_listener_bindings)", source)
        self.assertIn("self._remove_groove_listener_bindings(self._groove_detail_listener_bindings)", source)
        method = next(
            node for node in tap_class_node().body
            if isinstance(node, ast.FunctionDef) and node.name == "_handle_groove_edit"
        )
        attributes = [child.attr for child in ast.walk(method) if isinstance(child, ast.Attribute)]
        self.assertIn("begin_undo_step", attributes)
        self.assertIn("end_undo_step", attributes)
        self.assertIn("_send_groove_edit_result", attributes)


class MutatorPatternTests(unittest.TestCase):
    _mutator_pattern_roles = extracted_method("_mutator_pattern_roles")

    def test_repeated_a_and_b_prime_patterns_use_the_expected_sections(self):
        expected = {
            19: [0, 0, 0, 5],
            20: [0, 0, 0, 5, 0, 0, 0, 13],
            21: [0, 0, 0, 0, 0, 0, 0, 5],
            22: [0, 0, 0, 0, 0, 0, 0, 5, 0, 0, 0, 0, 0, 0, 0, 13],
        }
        for preset, roles in expected.items():
            with self.subTest(preset=preset):
                self.assertEqual(self._mutator_pattern_roles(preset), roles)
                if 13 in roles:
                    self.assertEqual(roles[-1], 13)
                    self.assertIn(5, roles)


if __name__ == "__main__":
    unittest.main()
