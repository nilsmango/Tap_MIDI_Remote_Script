"""Portable waveform readers for Ableton Live Remote Scripts."""

import math
import struct
import sys
import time


_PCM_SUBFORMAT_GUID = bytes((
    0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00,
    0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71,
))
_FLOAT_SUBFORMAT_GUID = b'\x03' + _PCM_SUBFORMAT_GUID[1:]
_AIFC_FIXED_BITS = {b'in24': 24, b'in32': 32, b'fl32': 32, b'fl64': 64, b'raw ': 8}

_SAMPLE_PREVIEW_POINTS = 112
_SAMPLE_PREVIEW_MAX_CHUNKS = 128
_SAMPLE_PREVIEW_MAX_CHANNELS = 64
_SAMPLE_PREVIEW_FRAMES_PER_POINT = 96
_SAMPLE_PREVIEW_SAMPLES_PER_POINT = 256


def _wave_format(format_data, chunk_size, allow_float=False):
    if len(format_data) < 16:
        raise ValueError('Truncated WAVE format chunk')
    format_code, channels, rate, _, block_alignment, bits = struct.unpack(
        '<HHIIHH', format_data[:16]
    )
    if format_code == 0xFFFE:
        if len(format_data) < 40:
            raise ValueError('Incomplete extensible WAVE format')
        extension_size, valid_bits = struct.unpack('<HH', format_data[16:20])
        if extension_size < 22 or 18 + extension_size > chunk_size:
            raise ValueError('Invalid extensible WAVE format size')
        subformat = format_data[24:40]
        if subformat == _PCM_SUBFORMAT_GUID and 1 <= valid_bits <= bits:
            format_code = 1
        elif allow_float and subformat == _FLOAT_SUBFORMAT_GUID and valid_bits == bits:
            format_code = 3
        else:
            raise ValueError('Unsupported extensible WAVE format')

    floating = format_code == 3 and allow_float
    sample_width = bits // 8
    if channels < 1 or rate < 1 or block_alignment != channels * sample_width:
        raise ValueError('Invalid WAVE format')
    if (floating and bits in (32, 64)) or (format_code == 1 and bits in (8, 16, 24, 32)):
        return channels, sample_width, block_alignment, floating
    raise ValueError('Unsupported WAVE format')


def pcm16_peak(frame_data, audioop_module=None):
    """Return a PCM16 peak, using audioop only as an optional fast path."""
    if len(frame_data) % 2:
        raise ValueError('Incomplete 16-bit PCM sample')
    if not frame_data:
        return 0
    if audioop_module is not None:
        try:
            return audioop_module.max(frame_data, 2)
        except Exception:
            pass
    return max(abs(sample[0]) for sample in struct.iter_unpack('<h', frame_data))


class PCMWaveReader:
    """Read uncompressed little-endian PCM WAVE without importing wave.py."""

    def __init__(self, path):
        self._file = open(path, 'rb')
        self._frames_read = 0
        self._channels = 0
        self._sample_width = 0
        self._block_alignment = 0
        self._frame_count = 0
        try:
            header = self._file.read(12)
            if (len(header) != 12 or header[:4] != b'RIFF'
                    or header[8:12] != b'WAVE'):
                raise ValueError('Not a RIFF WAVE file')
            riff_size = struct.unpack('<I', header[4:8])[0]
            if riff_size < 4:
                raise ValueError('Invalid RIFF size')

            self._file.seek(0, 2)
            file_size = self._file.tell()
            riff_end = 8 + riff_size
            scan_end = min(riff_end, file_size)
            self._file.seek(12)

            format_info = None
            data_offset = None
            data_size = None
            while self._file.tell() + 8 <= scan_end:
                chunk_header = self._file.read(8)
                if len(chunk_header) != 8:
                    break
                chunk_id, chunk_size = struct.unpack('<4sI', chunk_header)
                chunk_start = self._file.tell()
                chunk_end = chunk_start + chunk_size + (chunk_size & 1)
                if chunk_end > riff_end:
                    raise ValueError('WAVE chunk exceeds RIFF boundary')

                if chunk_id == b'fmt ':
                    if chunk_size < 16:
                        raise ValueError('Invalid WAVE format chunk')
                    format_data = self._file.read(min(chunk_size, 40))
                    format_info = _wave_format(format_data, chunk_size)[:3]
                elif chunk_id == b'data' and data_offset is None:
                    data_offset = chunk_start
                    data_size = chunk_size

                if format_info is not None and data_offset is not None:
                    break
                self._file.seek(chunk_end)

            if format_info is None or data_offset is None:
                raise ValueError('Missing WAVE format or data chunk')

            self._channels, self._sample_width, self._block_alignment = format_info
            if data_size % self._block_alignment:
                raise ValueError('Incomplete PCM frame in WAVE data')
            self._frame_count = data_size // self._block_alignment
            self._file.seek(data_offset)
        except Exception:
            self._file.close()
            raise

    def getnchannels(self):
        return self._channels

    def getsampwidth(self):
        return self._sample_width

    def getnframes(self):
        return self._frame_count

    def getcomptype(self):
        return 'NONE'

    def tell(self):
        return self._frames_read

    def readframes(self, count):
        remaining = self._frame_count - self._frames_read
        frames = min(max(0, count), remaining)
        length = frames * self._block_alignment
        data = self._file.read(length)
        if len(data) != length:
            raise EOFError('Truncated WAVE data chunk')
        self._frames_read += frames
        return data

    def close(self):
        self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class PCM16MonoWaveReader(PCMWaveReader):
    """Read the 16-bit mono PCM WAVE produced by macOS afconvert."""

    def __init__(self, path):
        super().__init__(path)
        if self.getnchannels() != 1 or self.getsampwidth() != 2:
            self.close()
            raise ValueError('Expected 16-bit mono PCM WAVE')


def _pcm_block_peak(frame_data, sample_width, audioop_module=None):
    """Return the largest absolute PCM sample in one complete frame block."""
    if sample_width < 1 or len(frame_data) % sample_width:
        raise ValueError('Incomplete PCM sample')
    if not frame_data:
        return 0
    if audioop_module is not None:
        try:
            if sample_width == 1:
                # WAVE 8-bit PCM is unsigned; audioop treats 8-bit samples as signed.
                frame_data = audioop_module.bias(frame_data, 1, -128)
            return audioop_module.max(frame_data, sample_width)
        except Exception:
            pass
    if sample_width == 1:
        return max(
            (abs(sample[0] - 128) for sample in struct.iter_unpack('B', frame_data)),
            default=0,
        )
    if sample_width == 2:
        samples = struct.iter_unpack('<h', frame_data)
    elif sample_width == 3:
        peak = 0
        for offset in range(0, len(frame_data), 3):
            sample = (
                frame_data[offset] |
                (frame_data[offset + 1] << 8) |
                (frame_data[offset + 2] << 16)
            )
            if sample & 0x800000:
                sample -= 0x1000000
            peak = max(peak, abs(sample))
        return peak
    elif sample_width == 4:
        samples = struct.iter_unpack('<i', frame_data)
    else:
        raise ValueError('Unsupported PCM sample width')
    return max((abs(sample[0]) for sample in samples), default=0)


def decode_pcm_waveform(path, cancelled=None, audioop_module=None):
    """Decode little-endian PCM WAVE into at most 512 normalized peaks.

    Parsing is self-contained so it works in Live runtimes without wave.py or
    audioop. audioop is used only when a caller supplies it as an optional
    native acceleration; the struct implementation always remains available.
    Unsupported, malformed, compressed, or unreadable files return no peaks.
    """
    cancelled = cancelled or (lambda: False)
    try:
        if cancelled():
            return []
        with PCMWaveReader(path) as audio_file:
            channels = audio_file.getnchannels()
            sample_width = audio_file.getsampwidth()
            frame_count = audio_file.getnframes()
            if (
                channels < 1
                or sample_width not in (1, 2, 3, 4)
                or audio_file.getcomptype() != 'NONE'
                or frame_count <= 0
            ):
                return []

            point_count = min(512, frame_count)
            peaks = []
            bytes_per_frame = channels * sample_width
            frames_read = 0
            bytes_since_yield = 0

            for point_index in range(point_count):
                end_frame = ((point_index + 1) * frame_count) // point_count
                remaining = end_frame - frames_read
                point_peak = 0
                while remaining > 0:
                    if cancelled():
                        return []
                    frames_per_chunk_limit = max(1, 65536 // bytes_per_frame)
                    chunk_frames = min(8192, frames_per_chunk_limit, remaining)
                    frame_data = audio_file.readframes(chunk_frames)
                    if len(frame_data) != chunk_frames * bytes_per_frame:
                        raise EOFError('Truncated PCM WAVE data')
                    point_peak = max(
                        point_peak,
                        _pcm_block_peak(frame_data, sample_width, audioop_module),
                    )
                    frames_read += chunk_frames
                    remaining -= chunk_frames
                    bytes_since_yield += len(frame_data)
                    if bytes_since_yield >= 1024 * 1024:
                        time.sleep(0.001)
                        bytes_since_yield = 0
                peaks.append(point_peak)

            maximum_peak = max(peaks) if peaks else 0
            if maximum_peak > 0:
                return [
                    max(0, min(127, int(round(float(value) * 127.0 / maximum_peak))))
                    for value in peaks
                ]
            return [0 for _ in peaks]
    except Exception:
        return []


def _aiff_format(format_data, chunk_size, aifc):
    if len(format_data) < 18:
        raise ValueError('Truncated AIFF common chunk')
    channels, frame_count, bits, rate_exponent, rate_mantissa = struct.unpack(
        '>HIHHQ', format_data[:18]
    )
    if not (0 < rate_exponent < 0x7FFF and rate_mantissa >> 63):
        raise ValueError('Invalid AIFF sample rate')
    compression = b'NONE'
    if aifc:
        if len(format_data) < 23 or 23 + format_data[22] > chunk_size:
            raise ValueError('Truncated AIFC compression info')
        compression = format_data[18:22]
    if compression in (b'NONE', b'twos', b'sowt'):
        supported = 1 <= bits <= 32
    else:
        supported = bits == _AIFC_FIXED_BITS.get(compression)
    if not supported:
        raise ValueError('Unsupported AIFF format')
    byte_order = '<' if compression == b'sowt' else '>'
    floating = compression in (b'fl32', b'fl64')
    return channels, (bits + 7) // 8, frame_count, byte_order, floating, compression == b'raw '


def _sample_preview_layout(audio_file, cancelled):
    header = audio_file.read(12)
    kind = header[8:12]
    wave = header[:4] == b'RIFF' and kind == b'WAVE'
    if not wave and (header[:4] != b'FORM' or kind not in (b'AIFF', b'AIFC')):
        raise ValueError('Unsupported sample format')
    chunk_header = struct.Struct('<4sI' if wave else '>4sI')
    _, form_size = chunk_header.unpack_from(header)
    form_end = 8 + form_size
    if form_size < 4 or form_end > audio_file.seek(0, 2):
        raise ValueError('Truncated sample container')

    format_id, data_id = (b'fmt ', b'data') if wave else (b'COMM', b'SSND')
    format_data = None
    data_offset = None
    chunk_offset = 12
    aifc = kind == b'AIFC'
    version_seen = not aifc
    for _ in range(_SAMPLE_PREVIEW_MAX_CHUNKS):
        if cancelled and cancelled():
            raise ValueError('Cancelled sample preview')
        if chunk_offset + 8 > form_end:
            break
        audio_file.seek(chunk_offset)
        chunk_id, chunk_size = chunk_header.unpack(audio_file.read(8))
        chunk_start = chunk_offset + 8
        chunk_end = chunk_start + chunk_size
        if chunk_end > form_end:
            raise ValueError('Sample chunk exceeds its container')
        # Alignment is only needed before the next chunk. Some Live 808
        # samples end immediately after an odd-length 24-bit AIFF sound chunk.
        chunk_offset = chunk_end + (chunk_size & 1)
        if chunk_id == format_id:
            if format_data is not None or not version_seen:
                raise ValueError('Invalid sample format chunk order')
            format_size = chunk_size
            format_data = audio_file.read(min(format_size, 40))
        elif chunk_id == data_id:
            if data_offset is not None or not version_seen:
                raise ValueError('Invalid sample data chunk order')
            data_offset, data_size = chunk_start, chunk_size
            if not wave:
                if data_size < 8:
                    raise ValueError('Invalid AIFF sound chunk')
                offset, _ = struct.unpack('>II', audio_file.read(8))
                data_offset += 8 + offset
                data_size -= 8 + offset
        elif aifc and chunk_id == b'FVER':
            if version_seen or chunk_size != 4 or audio_file.read(4) != b'\xa2\x80\x51\x40':
                raise ValueError('Unsupported AIFC version')
            version_seen = True
        elif aifc and chunk_id == b'able':
            raise ValueError('Protected AIFC sample')

        if format_data is not None and data_offset is not None:
            break
    if format_data is None or data_offset is None:
        raise ValueError('Missing sample format or data chunk')

    if wave:
        channels, width, block_alignment, floating = _wave_format(
            format_data, format_size, allow_float=True,
        )
        frames, remainder = divmod(data_size, block_alignment)
        if remainder:
            raise ValueError('Incomplete WAVE sample frame')
        return data_offset, frames, channels, width, '<', floating, width == 1

    channels, width, frames, byte_order, floating, unsigned = (
        _aiff_format(format_data, format_size, aifc)
    )
    if data_size != frames * channels * width:
        raise ValueError('AIFF sound chunk does not match its frame count')
    return data_offset, frames, channels, width, byte_order, floating, unsigned


def _sample_preview_peak(data, width, byte_order, floating, unsigned, audioop_module):
    if audioop_module is not None and not floating:
        try:
            native_data = data
            if unsigned:
                native_data = audioop_module.bias(data, 1, -128)
            elif width > 1 and (byte_order == '<') != (sys.byteorder == 'little'):
                native_data = audioop_module.byteswap(data, width)
            return audioop_module.max(native_data, width)
        except Exception:
            # The original bytes are still needed if native peak detection fails.
            pass
    if floating:
        code = 'f' if width == 4 else 'd'
        peak = 0.0
        for (value,) in struct.iter_unpack(byte_order + code, data):
            if not math.isfinite(value):
                raise ValueError('Invalid floating-point sample')
            absolute = abs(value)
            if absolute > peak:
                peak = absolute
        return peak
    if unsigned:
        return max(max(data) - 128, 128 - min(data))
    if width == 3:
        if byte_order == '<':
            return max(abs((high << 8) | low) for low, high in struct.iter_unpack('<Bh', data))
        return max(abs((high << 8) | low) for high, low in struct.iter_unpack('>hB', data))
    code = {1: 'b', 2: 'h', 4: 'i'}[width]
    values = struct.unpack('{}{}{}'.format(byte_order, len(data) // width, code), data)
    return max(-min(values), max(values))


def decode_sample_preview(path, cancelled=None, audioop_module=None):
    """Read up to 112 normalized peaks from uncompressed WAVE or AIFF samples."""
    try:
        if cancelled and cancelled():
            return []
        # Unbuffered reads keep the I/O bound independent of the spacing of windows.
        with open(path, 'rb', buffering=0) as audio_file:
            offset, frames, channels, width, byte_order, floating, unsigned = (
                _sample_preview_layout(audio_file, cancelled)
            )
            if frames < 1 or not (1 <= channels <= _SAMPLE_PREVIEW_MAX_CHANNELS):
                return []
            bytes_per_frame = channels * width
            point_count = min(_SAMPLE_PREVIEW_POINTS, frames)
            frames_per_point = min(
                _SAMPLE_PREVIEW_FRAMES_PER_POINT,
                _SAMPLE_PREVIEW_SAMPLES_PER_POINT // channels,
            )

            def peak_at(start, count):
                length = count * bytes_per_frame
                if all_data is None:
                    audio_file.seek(offset + start * bytes_per_frame)
                    block = audio_file.read(length)
                else:
                    start_byte = start * bytes_per_frame
                    block = all_data[start_byte:start_byte + length]
                if len(block) != length:
                    raise EOFError('Truncated sample data')
                return _sample_preview_peak(
                    block, width, byte_order, floating, unsigned, audioop_module,
                )

            all_data = None
            if frames <= point_count * frames_per_point:
                audio_file.seek(offset)
                all_data = memoryview(audio_file.read(frames * bytes_per_frame))

            peaks = []
            start = 0
            for point in range(point_count):
                if cancelled and cancelled():
                    return []
                end = (point + 1) * frames // point_count
                if end - start <= frames_per_point:
                    peaks.append(peak_at(start, end - start))
                else:
                    # Span each time bin so a short window at a sine's zero
                    # crossings does not hide a sustained bass sample.
                    window = frames_per_point // 4
                    last_start = end - window
                    span = last_start - start
                    peaks.append(max(
                        peak_at(start, window),
                        peak_at(start + span // 3, window),
                        peak_at(start + span * 2 // 3, window),
                        peak_at(last_start, window),
                    ))
                start = end
        if cancelled and cancelled():
            return []
        maximum = max(peaks)
        return [round(peak / maximum * 127) for peak in peaks] if maximum else [0] * len(peaks)
    except (EOFError, OSError, TypeError, ValueError, struct.error):
        return []
