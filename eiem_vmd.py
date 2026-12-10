"""Read MikuMikuDance motion without any Blender or game dependencies."""
from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import struct
import unicodedata


def normalize(name):
    return unicodedata.normalize('NFKC', name).strip()


def _name(value):
    return normalize(value.split(b'\0', 1)[0].decode('cp932', errors='replace'))


@dataclass(frozen=True)
class Track:
    frames: tuple
    values: tuple

    def interval(self, frame):
        index = bisect_right(self.frames, frame)
        if not index:
            return self.values[0], self.values[0], 0
        if index == len(self.frames):
            return self.values[-1], self.values[-1], 0
        before, after = self.frames[index - 1:index + 1]
        return self.values[index - 1], self.values[index], (frame - before) / (after - before)

    def weight(self, frame):
        before, after, part = self.interval(frame)
        return before + (after - before) * part

    def enabled(self, frame):
        index = bisect_right(self.frames, frame)
        return self.values[index - 1] if index else True


@dataclass(frozen=True)
class Motion:
    model: str
    bones: dict
    morphs: dict
    ik: dict
    ignored: tuple
    camera: Track | None = None


def read(path):
    with Path(path).open('rb') as stream:
        decode_name = lru_cache(maxsize=512)(_name)
        length = stream.seek(0, 2)
        stream.seek(0)

        def take(size):
            if size > length - stream.tell():
                raise ValueError('VMD 数据截断')
            return stream.read(size)

        def read_count(stride, optional=False):
            if optional and stream.tell() == length:
                return 0
            count, = struct.unpack('<I', take(4))
            if count * stride > length - stream.tell():
                raise ValueError('VMD 记录数量超出文件范围')
            return count

        def tracks(rows):
            output = {}
            for row in rows:
                name = decode_name(row[0])
                if name:
                    output.setdefault(name, {})[row[1]] = row[2:]
            return output

        def freeze(rows):
            return {name: Track(*map(tuple, zip(*sorted(values.items()))))
                    for name, values in rows.items()}

        signature = take(30).rstrip(b'\0 ')
        if signature not in (b'Vocaloid Motion Data 0002', b'Vocaloid Motion Data file'):
            raise ValueError('请选择有效的 VMD 0001 或 0002 文件')
        model = _name(take(20 if signature.endswith(b'0002') else 10))

        bone_record = struct.Struct('<15sI7f64s')
        bone_count = read_count(bone_record.size)

        def bone_rows():
            for row in bone_record.iter_unpack(take(bone_count * bone_record.size)):
                name, frame, *values, interpolators = row
                if not all(map(math.isfinite, values)) or max(interpolators[:16]) > 127:
                    raise ValueError('VMD 骨骼关键帧包含无效数值')
                yield name, frame, tuple(values[:3]), tuple(values[3:]), interpolators[:16]

        bones = tracks(bone_rows())
        morph_record = struct.Struct('<15sIf')
        morph_count = read_count(morph_record.size, optional=True)
        morphs = tracks(morph_record.iter_unpack(take(morph_count * morph_record.size)))
        if any(not math.isfinite(value[0]) for values in morphs.values() for value in values.values()):
            raise ValueError('VMD 表情权重包含无效数值')
        morphs = {name: {frame: value[0] for frame, value in values.items()}
                  for name, values in morphs.items()}

        camera_record = struct.Struct('<If3f3f24sIB')
        camera_count = read_count(camera_record.size, optional=True)
        camera_frames = {}
        for row in camera_record.iter_unpack(take(camera_count * camera_record.size)):
            frame, distance, px, py, pz, rx, ry, rz, interp, fov, ortho = row
            if (not all(map(math.isfinite, (distance, px, py, pz, rx, ry, rz)))
                    or max(interp) > 127 or fov < 1 or fov > 179):
                raise ValueError('VMD 相机关键帧包含无效数值')
            camera_frames[frame] = (distance, (px, py, pz), (rx, ry, rz), interp, int(fov), bool(ortho))
        camera = (Track(*map(tuple, zip(*sorted(camera_frames.items()))))
                  if camera_frames else None)

        ignored = []
        for label, stride in (('灯光', 28), ('阴影', 9)):
            count = read_count(stride, optional=True)
            if count:
                ignored.append(label)
                stream.seek(stride * count, 1)

        ik = {}
        for _ in range(read_count(9, optional=True)):
            frame, _visible = struct.unpack('<IB', take(5))
            for _ in range(read_count(21)):
                name, enabled = struct.unpack('<20sB', take(21))
                if name := _name(name):
                    ik.setdefault(name, {})[frame] = bool(enabled)
        if stream.tell() != length:
            raise ValueError('VMD 末尾有无法识别的数据')
        return Motion(model, freeze(bones), freeze(morphs), freeze(ik), tuple(ignored), camera)


def _solve_bezier(x1, y1, x2, y2, phase):
    if phase in (0, 1) or (x1 == y1 and x2 == y2):
        return phase

    def axis(a, b, t):
        u = 1 - t
        return (3 * t * u * (u * a + t * b)) / 127 + t ** 3

    low, high = 0.0, 1.0
    for _ in range(16):
        middle = (low + high) / 2
        if axis(x1, x2, middle) < phase:
            low = middle
        else:
            high = middle
    return axis(y1, y2, (low + high) / 2)


def bezier(controls, channel, phase):
    x1, y1, x2, y2 = (controls[channel + 4 * index] for index in range(4))
    return _solve_bezier(x1, y1, x2, y2, phase)


def camera_bezier(controls, channel, phase):
    """Evaluate 1 of 6 VMD camera channels (X, Y, Z, Rot, Dist, Fov); layout is [x1, x2, y1, y2]."""
    base = channel * 4
    x1, x2, y1, y2 = controls[base], controls[base + 1], controls[base + 2], controls[base + 3]
    return _solve_bezier(x1, y1, x2, y2, phase)


def camera_cuts(track):
    """Return sorted VMD keyframe numbers where the interval [f_i -> f_{i+1}] is a 1-frame hard cut."""
    if not track or len(track.frames) < 2:
        return ()
    return tuple(track.frames[i] for i in range(len(track.frames) - 1)
                 if track.frames[i + 1] - track.frames[i] <= 1)
