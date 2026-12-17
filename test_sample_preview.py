import math
import pathlib
import struct
import tempfile
import unittest
from unittest import mock

from tap_wave import decode_sample_preview


def chunk(name, data, order):
    return struct.pack(order + '4sI', name, len(data)) + data + b'\0' * (len(data) & 1)


def wave_format(bits, channels=1, format_code=1):
    alignment = channels * bits // 8
    return struct.pack('<HHIIHH', format_code, channels, 48000, 48000 * alignment, alignment, bits)


def wave_file(data, bits, channels=1, format_code=1, extra_format=b'', metadata=b''):
    fmt = wave_format(bits, channels, format_code) + extra_format
    body = b'WAVE' + metadata + chunk(b'fmt ', fmt, '<') + chunk(b'data', data, '<')
    return struct.pack('<4sI', b'RIFF', len(body)) + body


def aiff_file(data, bits, frames, compression=None, offset=0, protected=False):
    # AIFF stores 48 kHz as an 80-bit extended float.
    rate = struct.pack('>HQ', 0x400E, 0xBB80000000000000)
    common = struct.pack('>HIH', 1, frames, bits) + rate
    if compression:
        version = chunk(b'FVER', b'\xa2\x80\x51\x40', '>')
        body = b'AIFC' + version
        if protected:
            body += chunk(b'able', b'', '>')
        common += compression + b'\x01x'
    else:
        body = b'AIFF'
    sound = struct.pack('>II', offset, 0) + b'\0' * offset + data
    body += chunk(b'COMM', common, '>') + chunk(b'SSND', sound, '>')
    return struct.pack('>4sI', b'FORM', len(body)) + body


class SamplePreviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = pathlib.Path(self.directory.name) / 'sample'

    def decode(self, payload, **kwargs):
        self.path.write_bytes(payload)
        return decode_sample_preview(self.path, **kwargs)

    def test_pcm_wave_widths_and_unsigned_silence(self):
        for bits in (8, 16, 24, 32):
            with self.subTest(bits=bits):
                if bits == 8:
                    payload = bytes((128, 124, 136))
                else:
                    payload = b''.join(
                        sample.to_bytes(bits // 8, 'little', signed=True)
                        for sample in (0, -4, 8)
                    )
                self.assertEqual(self.decode(wave_file(payload, bits)), [0, 64, 127])
        self.assertEqual(self.decode(wave_file(b'\x80' * 17, 8)), [0] * 17)

    def test_wave_extensible_pcm_and_float(self):
        guid_end = bytes.fromhex('00001000800000aa00389b71')
        extension = struct.pack('<HHII', 22, 24, 3, 1) + guid_end
        samples = struct.pack('<iiii', 20 << 8, -100 << 8, 200 << 8, 0)
        self.assertEqual(
            self.decode(wave_file(samples, 32, 2, 0xFFFE, extension)),
            [64, 127],
        )

        extension = struct.pack('<HHII', 22, 32, 4, 3) + guid_end
        self.assertEqual(
            self.decode(wave_file(struct.pack('<fff', -0.5, 0.25, 0), 32, 1, 0xFFFE, extension)),
            [127, 64, 0],
        )
        self.assertEqual(
            self.decode(wave_file(struct.pack('<dd', 0.0, 1.25), 64, format_code=3)),
            [0, 127],
        )

    def test_aiff_and_common_aifc_formats(self):
        for compression in (None, b'NONE', b'in24', b'sowt'):
            with self.subTest(compression=compression):
                byte_order = 'little' if compression == b'sowt' else 'big'
                samples = b''.join(
                    sample.to_bytes(3, byte_order, signed=True)
                    for sample in (-4, 0, 16)
                )
                self.assertEqual(
                    self.decode(aiff_file(samples, 24, 3, compression, offset=3)),
                    [32, 0, 127],
                )
        self.assertEqual(
            self.decode(aiff_file(struct.pack('>ff', 0.25, -0.5), 32, 2, b'fl32')),
            [64, 127],
        )
        self.assertEqual(self.decode(aiff_file(b'\x80\x7c\x88', 8, 3, b'raw ')), [0, 64, 127])

    def test_odd_final_aiff_chunk_needs_no_trailing_alignment_byte(self):
        audio = aiff_file(b'\x00\x00\x01' * 3, 24, 3)[:-1]
        audio = b'FORM' + struct.pack('>I', len(audio) - 8) + audio[8:]
        self.assertEqual(self.decode(audio), [127, 127, 127])
        self.assertEqual(self.decode(audio[:-1]), [])

    def test_native_peak_failure_keeps_original_unsigned_bytes(self):
        native = mock.Mock()
        native.bias.return_value = b'\x00'
        native.max.side_effect = RuntimeError('Peak operation unavailable')
        payload = wave_file(b'\x80\x40\xc0', 8)
        self.assertEqual(self.decode(payload, audioop_module=native), [0, 127, 127])
        self.assertTrue(native.bias.called)

    def test_malformed_and_unsupported_sources_return_no_peaks(self):
        cases = (
            wave_file(b'\x01\x00', 16)[:-1],
            wave_file(b'\x00', 16),
            wave_file(b'\x00\x01', 16, format_code=2),
            wave_file(struct.pack('<f', math.nan), 32, format_code=3),
            wave_file(b'\x00\x01', 16, metadata=chunk(b'JUNK', b'', '<') * 128),
            aiff_file(b'\x00\x01', 16, 3),
            aiff_file(b'\x00\x01', 16, 1, b'ulaw'),
            aiff_file(b'\x00\x01', 16, 1, b'NONE', protected=True),
            b'fLaC',
        )
        for index, payload in enumerate(cases):
            with self.subTest(case=index):
                self.assertEqual(self.decode(payload), [])

    def test_long_file_reads_bounded_windows_across_the_full_duration(self):
        frames_per_point = 100000
        frames = 112 * frames_per_point
        data_size = frames * 2
        with self.path.open('wb') as output:
            output.write(b'RIFF' + struct.pack('<I', 36 + data_size) + b'WAVE')
            output.write(chunk(b'fmt ', wave_format(16), '<'))
            output.write(b'data' + struct.pack('<I', data_size))
            data_start = output.tell()
            for frame, value in ((0, 1000), (55 * frames_per_point, -2000), (frames - 1, 4000)):
                output.seek(data_start + 2 * frame)
                output.write(struct.pack('<h', value))

        with self.path.open('rb', buffering=0) as source:
            reader = mock.MagicMock(wraps=source)
            reader.__enter__.return_value = reader
            with mock.patch('tap_wave.open', return_value=reader, create=True):
                peaks = decode_sample_preview(self.path)
        self.assertEqual(len(peaks), 112)
        self.assertEqual((peaks[0], peaks[55], peaks[-1]), (32, 64, 127))
        self.assertEqual(sum(peak > 0 for peak in peaks), 3)
        self.assertLess(sum(call.args[0] for call in reader.read.call_args_list), 22000)

    def test_sustained_bass_remains_visible_when_bins_align_with_its_period(self):
        period = 960  # 50 Hz at 48 kHz, exactly one period in each waveform bin.
        cycle = b''.join(
            struct.pack('<h', round(10000 * math.sin(math.tau * frame / period)))
            for frame in range(period)
        )
        samples = struct.pack('<h', 15000) + cycle[2:] + cycle * 111
        peaks = self.decode(wave_file(samples, 16))
        self.assertEqual(peaks[0], 127)
        self.assertGreater(min(peaks[1:]), 65)

    def test_cancellation_during_reads_discards_partial_results(self):
        cancelled = mock.Mock(side_effect=[False] * 8 + [True])
        payload = wave_file(struct.pack('<h', 1000) * 48000, 16)
        self.assertEqual(self.decode(payload, cancelled=cancelled), [])
        self.assertEqual(cancelled.call_count, 9)


if __name__ == '__main__':
    unittest.main()
