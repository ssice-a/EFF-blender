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
    raw = value.split(b'\0', 1)[0]
    if not raw and len(value) > 1 and value[0] == 0:
        # Handle rare leading NUL CP932 encoding artifact from older converters
        raw = value[1:].split(b'\0', 1)[0]
    return normalize(raw.decode('cp932', errors='replace'))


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
                if not all(map(math.isfinite, values)):
                    raise ValueError('VMD 骨骼关键帧包含无效数值')
                # Official MMD VMD 64-byte bone interpolation table (4 rows x 16 bytes):
                #   Row 0 (X): [0, 4, 8, 12]   Row 1 (Y): [16, 20, 24, 28]
                #   Row 2 (Z): [32, 36, 40, 44] Row 3 (R): [48, 52, 56, 60]
                # MMD zeroes row0[2..3] when saving, so reading interpolators[:16]
                # silently corrupted Z_x1 and R_x1 to 0 on 100% of MMD-saved VMDs!
                # Extract channel-major 16 bytes [X_x1,X_y1,X_x2,X_y2, Y..., Z..., R...],
                # falling back to row0 only if an entire non-X row is zeroed by a minimal writer.
                c = []
                for ch in range(4):
                    base = ch * 16
                    quad = (interpolators[base], interpolators[base + 4],
                            interpolators[base + 8], interpolators[base + 12])
                    if ch > 0 and quad == (0, 0, 0, 0):
                        r0 = (interpolators[ch], interpolators[ch + 4],
                              interpolators[ch + 8], interpolators[ch + 12])
                        if r0 != (0, 0, 0, 0):
                            quad = r0
                    c.extend(127 if v > 127 else v for v in quad)
                yield name, frame, tuple(values[:3]), tuple(values[3:]), bytes(c)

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
            if not all(map(math.isfinite, (distance, px, py, pz, rx, ry, rz))):
                raise ValueError('VMD 相机关键帧包含无效数值')
            interp_clamped = bytes(127 if b > 127 else b for b in interp)
            fov_clamped = max(1, min(179, int(fov)))
            camera_frames[frame] = (distance, (px, py, pz), (rx, ry, rz), interp_clamped, fov_clamped, bool(ortho))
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
                # MMD only guarantees the first 15 bytes of IK bone names; trailing bytes 15..19 can hold junk.
                if name := _name(name[:15]):
                    ik.setdefault(name, {})[frame] = bool(enabled)
        return Motion(model, freeze(bones), freeze(morphs), freeze(ik), tuple(ignored), camera)


@lru_cache(maxsize=32768)
def _solve_bezier(x1, y1, x2, y2, phase):
    if phase <= 0.0:
        return 0.0
    if phase >= 1.0:
        return 1.0
    if x1 == y1 and x2 == y2:
        return phase
    low, high = 0.0, 1.0
    for _ in range(20):
        t = (low + high) * 0.5
        u = 1.0 - t
        if (3.0 * t * u * (u * x1 + t * x2)) / 127.0 + t * t * t < phase:
            low = t
        else:
            high = t
    t = (low + high) * 0.5
    u = 1.0 - t
    return (3.0 * t * u * (u * y1 + t * y2)) / 127.0 + t * t * t


def bezier(controls, channel, phase):
    """Evaluate 1 of 4 VMD bone channels (0=X, 1=Y, 2=Z, 3=Rot); canonical layout is channel-major [x1,y1,x2,y2]."""
    base = channel * 4
    return _solve_bezier(
        controls[base],
        controls[base + 1],
        controls[base + 2],
        controls[base + 3],
        phase,
    )


def camera_bezier(controls, channel, phase):
    """Evaluate 1 of 6 VMD camera channels (X, Y, Z, Rot, Dist, Fov); layout is [x1, x2, y1, y2]."""
    base = channel * 4
    x1, x2, y1, y2 = controls[base], controls[base + 1], controls[base + 2], controls[base + 3]
    return _solve_bezier(x1, y1, x2, y2, phase)


def is_camera_hard_cut(prev_val, next_val, dt_frames) -> bool:
    """Distinguish a true MMD 1-frame camera cut from a smooth 1-frame shake or 30fps baked camera."""
    if dt_frames > 1:
        return False
    d0, p0, r0, _i0, fov0, _o0 = prev_val
    d1, p1, r1, _i1, fov1, _o1 = next_val
    dp = math.sqrt((p1[0] - p0[0]) ** 2 + (p1[1] - p0[1]) ** 2 + (p1[2] - p0[2]) ** 2)
    dr = max(abs(r1[0] - r0[0]), abs(r1[1] - r0[1]), abs(r1[2] - r0[2]))
    dd = abs(d1 - d0)
    dfov = abs(float(fov1) - float(fov0))
    return (dp > 1.5) or (dr > math.radians(8.0)) or (dd > 3.0) or (dfov > 5.0)


def camera_cuts(track):
    """Return sorted VMD keyframe numbers where the interval [f_i -> f_{i+1}] is a true 1-frame hard cut."""
    if not track or len(track.frames) < 2:
        return ()
    return tuple(
        track.frames[i] for i in range(len(track.frames) - 1)
        if is_camera_hard_cut(track.values[i], track.values[i + 1], track.frames[i + 1] - track.frames[i])
    )
