"""EFF Physics authoring interchange; contains no live native identifiers.

Capsule span is the distance between cap centres. Native SetSize length is
therefore span + start radius + end radius.
"""
import math
import re
import struct
from pathlib import Path

MAGIC = b"EFFPHYS\0"
VERSION = 5  # Version 2 belongs to the native source-graph format.
MESH_VERSION = 6
COORDINATE = "unity-y-up-left-handed"
PARAMETERS = ("gravity", "stablizationTimeAfterReset", "gravityFalloff",
              "blendWeight", "animationPoseRatio")
DEFAULTS = dict(zip(PARAMETERS, (9.8, 0.1, 0.0, 1.0, 0.0)))
MESH_CLOTH = 0
BONE_CLOTH = 1
BONE_SPRING = 10
BONE_CONNECTION_MODES = (0, 1, 2, 3)
ROLES = ("FIXED", "MOVE", "IGNORE")
SHAPES = ("SPHERE", "CAPSULE")
LIMIT = 16 * 1024 * 1024
MAX_CURVE_KEYS = 64
MAX_NATIVE_PARAMETERS = 4096
_NATIVE_PATH = re.compile(r"serializeData(?:\.[A-Za-z_][A-Za-z0-9_]*|\.[0-9]+)+\Z")
_FORBIDDEN_NATIVE_ROOTS = {
    "sourceRenderers", "paintMaps", "rootBones", "ignoreFromRootBones",
    "colliderList", "verificationResult",
}


def default_radius():
    return {"value": 0.006, "useCurve": True, "keys": [
        {"time": 0.0, "value": 1.0, "inSlope": 0.0, "outSlope": 0.0,
         "weightedMode": 0, "inWeight": 1 / 3, "outWeight": 1 / 3},
        {"time": 1.0, "value": 1.0, "inSlope": 0.0, "outSlope": 0.0,
         "weightedMode": 0, "inWeight": 1 / 3, "outWeight": 1 / 3},
    ], "preInfinity": 2, "postInfinity": 2, "rotationOrder": 4}


def cloth_transition_keys():
    keys = default_radius()["keys"]
    for index, key in enumerate(keys):
        key.update(value=float(index), inSlope=1.0, outSlope=1.0)
    return keys


def default_bone_cloth():
    """Shared authoring values for the editable BeyondBoneCloth fields."""
    def curve(value):
        flat = default_radius()
        return {"value": value, "useCurve": False, "curve": {
            "m_Curve": flat["keys"], "m_PreInfinity": flat["preInfinity"],
            "m_PostInfinity": flat["postInfinity"], "m_RotationOrder": flat["rotationOrder"]}}

    def limit(value, enabled=False):
        return {"value": value, "use": enabled}

    return {
        "clothType": BONE_CLOTH,
        "connectionMode": 0,
        **DEFAULTS,
        "gravityDirection": {"x": 0.0, "y": -1.0, "z": 0.0},
        "damping": curve(0.05),
        "angleRestorationConstraint": {"useAngleRestoration": True, "stiffness": curve(0.5),
                                       "velocityAttenuation": 0.8, "gravityFalloff": 0.0},
        "angleLimitConstraint": {"useAngleLimit": False, "limitAngle": curve(60.0), "stiffness": 1.0},
        "distanceConstraint": {"stiffness": curve(1.0)},
        "tetherConstraint": {"distanceCompression": 0.4},
        "triangleBendingConstraint": {"stiffness": 1.0},
        "inertiaConstraint": {
            "worldInertia": 1.0, "localInertia": 1.0, "movementInertiaSmoothing": 0.4,
            "depthInertia": 0.0, "anchorInertia": 0.0, "centrifualAcceleration": 0.0,
            "movementSpeedLimit": limit(5.0, True), "rotationSpeedLimit": limit(720.0, True),
            "localMovementSpeedLimit": limit(5.0), "localRotationSpeedLimit": limit(720.0),
            "particleSpeedLimit": limit(4.0, True), "teleportMode": 0,
            "teleportDistance": 0.5, "teleportRotation": 90.0,
        },
        "motionConstraint": {"useMaxDistance": False, "maxDistance": curve(0.3),
                             "useBackstop": False, "backstopRadius": 0.1,
                             "backstopDistance": curve(0.0), "stiffness": 1.0},
        "wind": {"influence": 1.0, "frequency": 1.0, "turbulence": 1.0, "blend": 0.7,
                 "synchronization": 0.7, "depthWeight": 0.0, "movingWind": 0.0},
        "colliderCollisionConstraint": {"mode": 1, "friction": 0.05, "limitDistance": curve(0.05)},
        "selfCollisionConstraint": {"selfMode": 0, "surfaceThickness": curve(0.005),
                                     "syncMode": 0, "clothMass": 0.0},
        "updateMode": 10, "clothSimulateWeight": 1.0, "rotationalInterpolation": 0.5,
        "rootRotation": 0.0, "resetSimulationToAnimationPoseWhenWeightLow": False,
        "resetSimulationToAnimationPoseWeightThreshold": 0.01,
        "clothAnimatorAbilityLODThreshold": 2, "clothAnimatorLODThreshold": 9, "clothLodFadeTime": 2.0,
        "cullingSettings": {"cameraCullingMode": 30, "cameraCullingMethod": 0,
                            "distanceCullingLength": limit(30.0), "distanceCullingFadeRatio": 0.2},
    }


def default_mesh_cloth(*, transition=False):
    values = default_bone_cloth()
    values["clothType"] = MESH_CLOTH
    values["reductionSetting"] = {"simpleDistance": 0.0, "shapeDistance": 0.0}
    if transition:
        motion = values["motionConstraint"]
        motion["useMaxDistance"] = True
        motion["maxDistance"]["useCurve"] = True
        motion["maxDistance"]["curve"]["m_Curve"] = cloth_transition_keys()
    return values


def require(condition, message):
    if not condition:
        raise ValueError("Physics: " + message)


def keys(value, expected, label):
    require(isinstance(value, dict) and set(value) == set(expected.split()),
            label + " has missing or unsupported fields")


def string(value, label, empty=False):
    require(isinstance(value, str) and (empty or bool(value)) and
            len(value.encode("utf-8")) <= 4096 and "\0" not in value, label + " is invalid")


def identity(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value), "invalid author identity")


def path(value, empty=False):
    string(value, "bone/resource path", empty)
    require("\\" not in value and ":" not in value and
            (not value or all(p not in ("", ".", "..") for p in value.split("/"))), "invalid relative path")


def number(value, minimum=0.0, maximum=3.4028234663852886e38):
    require(type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum,
            "invalid numeric value")


def vector(value, count):
    require(isinstance(value, (list, tuple)) and len(value) == count, "invalid vector size")
    for item in value:
        number(item, -3.4028234663852886e38)


def native_parameter(value):
    keys(value, "path floating value", "native parameter")
    string(value["path"], "native parameter path")
    require(_NATIVE_PATH.fullmatch(value["path"]) is not None,
            "invalid native parameter path")
    root = value["path"].split(".", 2)[1]
    require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", root) is not None and
            root not in _FORBIDDEN_NATIVE_ROOTS and
            ".m_PathID" not in value["path"] and ".arrayBytes" not in value["path"],
            "native parameter cannot replace topology or runtime state")
    require(type(value["floating"]) is bool, "invalid native parameter type")
    if value["floating"]:
        number(value["value"], -3.4028234663852886e38)
    else:
        require(type(value["value"]) is int and -2147483648 <= value["value"] <= 2147483647,
                "invalid native integer parameter")


def validate(document, bone_paths=None):
    keys(document, "version purpose coordinate backend id skeleton groups colliders", "document")
    require(type(document["version"]) is int and document["version"] in (VERSION, MESH_VERSION),
            "unsupported version")
    require(document["purpose"] == "authoring", "unsupported resource purpose")
    require(document["coordinate"] == COORDINATE and document["backend"] == "BeyondDynamicBone",
            "unsupported coordinate/backend")
    identity(document["id"])
    path(document["skeleton"])
    require(document["skeleton"].endswith(".skeleton"), "missing Skeleton dependency")
    groups, colliders = document["groups"], document["colliders"]
    require(isinstance(groups, list) and 1 <= len(groups) <= 1024, "invalid group count")
    require(isinstance(colliders, list) and len(colliders) <= 4096, "invalid collider count")
    all_ids, collider_ids = set(), set()

    def unique(item):
        identity(item["id"])
        require(item["id"] not in all_ids, "duplicate author identity")
        all_ids.add(item["id"])
        string(item["name"], "display name")

    def bone(value):
        path(value, empty=True)
        require(bone_paths is None or value in bone_paths, "missing Skeleton bone: " + value)

    for collider in colliders:
        keys(collider, "id name bone shape position rotation radius span" +
             " endRadius alignedOnCenter", "collider")
        unique(collider)
        collider_ids.add(collider["id"])
        bone(collider["bone"])
        require(collider["shape"] in SHAPES, "unsupported collider type")
        vector(collider["position"], 3)
        vector(collider["rotation"], 4)
        require(abs(sum(x*x for x in collider["rotation"]) - 1) <= 0.001, "unnormalized rotation")
        number(collider["radius"], 1.401298464324817e-45)
        number(collider["endRadius"], 1.401298464324817e-45)
        require(type(collider["alignedOnCenter"]) is bool,
                "invalid collider alignment")
        number(collider["span"])
        require(collider["shape"] != "SPHERE" or
                (collider["span"] == 0 and collider.get("endRadius", collider["radius"]) == collider["radius"]),
                "sphere span and radii are invalid")
        if (collider["shape"] == "CAPSULE" and
                collider["alignedOnCenter"]):
            require(collider["span"] >= abs(collider["radius"] - collider["endRadius"]),
                    "centered capsule cannot represent the requested cap-centre span")
    used_colliders = set()
    mesh_claims = {}
    for group in groups:
        mesh_group = "meshParts" in group
        keys(group, "id name nodes parameters colliders" +
             " radius" +
             " nativeParameters" + (" meshParts" if mesh_group else ""), "group")
        unique(group)
        nodes = group["nodes"]
        if mesh_group:
            require(document["version"] == MESH_VERSION and nodes == [],
                    "MeshCloth groups require version 6 and use vertices")
            parts = group["meshParts"]
            require(isinstance(parts, dict) and parts, "MeshCloth has no mesh parts")
            roles = set()
            for part, points in parts.items():
                string(part, "MeshCloth part")
                require(isinstance(points, list) and points, "MeshCloth part has no vertices")
                by_position = {}
                for vertex in points:
                    require(isinstance(vertex, (list, tuple)) and len(vertex) == 4, "invalid MeshCloth vertex")
                    vector(vertex[:3], 3)
                    role = vertex[3]
                    require(type(role) is int and role in (0, 1, 2), "invalid MeshCloth vertex role")
                    # Native selection coordinates are float32, including when
                    # validation runs before the author document is encoded.
                    position = struct.unpack("<3f", struct.pack("<3f", *vertex[:3]))
                    require(by_position.setdefault(position, role) == role,
                            "coincident MeshCloth vertices have differing roles")
                    roles.add(role)
                claims = mesh_claims.setdefault(part, {})
                for position, role in by_position.items():
                    if role == 0:
                        continue
                    previous = claims.get(position)
                    if previous is None:
                        claims[position] = (role, group["name"])
                    else:
                        require(previous[0] == role == 1, "MeshCloth vertex overlap in %s: %s / %s" %
                                (part, previous[1], group["name"]))
            require({1, 2} <= roles, "MeshCloth needs fixed and moving vertices")
        else:
            require(isinstance(nodes, list) and 2 <= len(nodes) <= 16384, "a chain needs 2..16384 nodes")
        node_paths = set()
        for node in nodes:
            keys(node, "bone role", "node")
            bone(node["bone"])
            require(node["bone"] not in node_paths and node["role"] in ROLES, "duplicate node or invalid role")
            node_paths.add(node["bone"])
        roots = [n for n in nodes if n["bone"] == "" or n["bone"].rsplit("/", 1)[0]
                 not in node_paths or "/" not in n["bone"] and "" not in node_paths]
        root_paths = {node["bone"] for node in roots}
        require(mesh_group or bool(roots) and all(node["role"] == "FIXED" for node in roots),
                "each chain root must be fixed")
        require(all(node["role"] != "FIXED" or node["bone"] in root_paths for node in nodes),
                "only chain roots can be fixed")
        require(mesh_group or any(n["role"] == "MOVE" for n in nodes), "a chain needs a moving node")
        keys(group["parameters"], " ".join(PARAMETERS), "parameters")
        for name, value in group["parameters"].items():
            number(value, maximum=1.0 if name in PARAMETERS[2:] else 3.4028234663852886e38)
        radius = group["radius"]
        keys(radius, "value useCurve keys preInfinity postInfinity rotationOrder", "node radius")
        number(radius["value"], 1.401298464324817e-45)
        require(type(radius["useCurve"]) is bool, "invalid node radius curve switch")
        curve = radius["keys"]
        require(isinstance(curve, list) and 2 <= len(curve) <= MAX_CURVE_KEYS,
                "node radius curve needs 2..%d keys" % MAX_CURVE_KEYS)
        times = []
        for key in curve:
            keys(key, "time value inSlope outSlope weightedMode inWeight outWeight", "node radius key")
            number(key["time"], 0.0, 1.0); times.append(key["time"])
            number(key["value"])
            number(key["inSlope"], -3.4028234663852886e38)
            number(key["outSlope"], -3.4028234663852886e38)
            require(type(key["weightedMode"]) is int and 0 <= key["weightedMode"] <= 3,
                    "invalid node radius weighted mode")
            number(key["inWeight"], 0.0, 1.0); number(key["outWeight"], 0.0, 1.0)
        require(all(a < b for a, b in zip(times, times[1:])),
                "node radius key times must increase")
        for name in ("preInfinity", "postInfinity"):
            require(type(radius[name]) is int and -2147483648 <= radius[name] <= 2147483647,
                    "invalid node radius infinity mode")
        require(type(radius["rotationOrder"]) is int and 0 <= radius["rotationOrder"] <= 5,
                "invalid node radius rotation order")
        parameters = group["nativeParameters"]
        require(isinstance(parameters, list) and len(parameters) <= MAX_NATIVE_PARAMETERS,
                "invalid native parameter count")
        native_paths = set()
        for parameter in parameters:
            native_parameter(parameter)
            require(parameter["path"] not in native_paths, "duplicate native parameter path")
            native_paths.add(parameter["path"])
            if parameter["path"] == "serializeData.connectionMode":
                require(not parameter["floating"] and parameter["value"] in BONE_CONNECTION_MODES,
                        "invalid BoneCloth connection mode")
        refs = group["colliders"]
        require(isinstance(refs, list) and len(refs) <= 4096 and all(isinstance(r, str) for r in refs),
                "invalid collider references")
        require(len(set(refs)) == len(refs) and set(refs) <= collider_ids, "duplicate or missing collider reference")
        used_colliders.update(refs)
    require(used_colliders == collider_ids, "unreferenced collider in selected dependency closure")
    return document


class Writer:
    def __init__(self):
        self.data = bytearray()

    def raw(self, value):
        self.data.extend(value)

    def value(self, fmt, *values):
        self.raw(struct.pack("<" + fmt, *values))

    def string(self, value):
        data = value.encode("utf-8")
        self.value("I", len(data))
        self.raw(data)


class Reader:
    def __init__(self, data):
        require(len(data) <= LIMIT, "resource exceeds size limit")
        self.data, self.offset = data, 0

    def raw(self, size):
        require(size >= 0 and self.offset + size <= len(self.data), "truncated resource")
        value = self.data[self.offset:self.offset + size]
        self.offset += size
        return value

    def value(self, fmt):
        return struct.unpack("<" + fmt, self.raw(struct.calcsize("<" + fmt)))

    def count(self, maximum):
        value, = self.value("I")
        require(value <= maximum, "count exceeds limit")
        return value

    def string(self):
        return self.raw(self.count(4096)).decode("utf-8", "strict")


def encode(document):
    validate(document)
    w = Writer()
    w.raw(MAGIC)
    w.value("I", document["version"])
    for key in ("purpose", "coordinate", "backend", "id", "skeleton"):
        w.string(document[key])
    w.value("I", len(document["colliders"]))
    for c in document["colliders"]:
        for key in ("id", "name", "bone"):
            w.string(c[key])
        w.value("B", SHAPES.index(c["shape"]))
        w.value("3f", *c["position"])
        w.value("4f", *c["rotation"])
        w.value("3f", c["radius"], c["endRadius"], c["span"])
        w.value("B", int(c["alignedOnCenter"]))
    w.value("I", len(document["groups"]))
    for g in document["groups"]:
        w.string(g["id"])
        w.string(g["name"])
        if document["version"] == MESH_VERSION:
            parts = g.get("meshParts", {})
            w.value("I", len(parts))
            for part, points in parts.items():
                w.string(part)
                w.value("I", len(points))
                for point in points:
                    w.value("3fB", *point)
        w.value("I", len(g["nodes"]))
        for node in g["nodes"]:
            w.string(node["bone"])
            w.value("B", ROLES.index(node["role"]))
        w.value("5f", *(g["parameters"][key] for key in PARAMETERS))
        radius = g["radius"]
        w.value("fB", radius["value"], int(radius["useCurve"]))
        w.value("I", len(radius["keys"]))
        for key in radius["keys"]:
            w.value("4fI2f", key["time"], key["value"], key["inSlope"], key["outSlope"],
                    key["weightedMode"], key["inWeight"], key["outWeight"])
        w.value("3i", radius["preInfinity"], radius["postInfinity"], radius["rotationOrder"])
        w.value("I", len(g["nativeParameters"]))
        for parameter in g["nativeParameters"]:
            w.string(parameter["path"])
            w.value("B", int(parameter["floating"]))
            w.value("f" if parameter["floating"] else "i", parameter["value"])
        w.value("I", len(g["colliders"]))
        for ref in g["colliders"]:
            w.string(ref)
    require(len(w.data) <= LIMIT, "resource exceeds size limit")
    return bytes(w.data)


def decode(data):
    r = Reader(data)
    require(r.raw(8) == MAGIC, "invalid magic")
    version, = r.value("I")
    require(version in (VERSION, MESH_VERSION), "unsupported version")
    d = {"version": version}
    for key in ("purpose", "coordinate", "backend", "id", "skeleton"):
        d[key] = r.string()
    d["colliders"] = []
    for _ in range(r.count(4096)):
        c = {key: r.string() for key in ("id", "name", "bone")}
        shape, = r.value("B")
        require(shape < len(SHAPES), "unsupported collider type")
        c.update(shape=SHAPES[shape], position=list(r.value("3f")), rotation=list(r.value("4f")))
        c["radius"], c["endRadius"], c["span"] = r.value("3f")
        aligned, = r.value("B")
        require(aligned <= 1, "invalid collider alignment")
        c["alignedOnCenter"] = bool(aligned)
        d["colliders"].append(c)
    d["groups"] = []
    for _ in range(r.count(1024)):
        g = {"id": r.string(), "name": r.string(), "nodes": []}
        if version == MESH_VERSION:
            parts = {}
            for _ in range(r.count(4096)):
                part = r.string()
                require(part not in parts, "duplicate MeshCloth part")
                count = r.count((len(r.data) - r.offset) // 13)
                parts[part] = [r.value("3fB") for _ in range(count)]
            if parts:
                g["meshParts"] = parts
        for _ in range(r.count(16384)):
            bone, role = r.string(), r.value("B")[0]
            require(role < len(ROLES), "invalid node role")
            g["nodes"].append({"bone": bone, "role": ROLES[role]})
        g["parameters"] = dict(zip(PARAMETERS, r.value("5f")))
        value, use_curve = r.value("fB")
        radius = {"value": value, "useCurve": bool(use_curve), "keys": []}
        require(use_curve <= 1, "invalid node radius curve switch")
        for _ in range(r.count(MAX_CURVE_KEYS)):
            time, value, in_slope, out_slope, weighted_mode, in_weight, out_weight = r.value("4fI2f")
            radius["keys"].append({"time": time, "value": value, "inSlope": in_slope,
                "outSlope": out_slope, "weightedMode": weighted_mode,
                "inWeight": in_weight, "outWeight": out_weight})
        radius["preInfinity"], radius["postInfinity"], radius["rotationOrder"] = r.value("3i")
        g["radius"] = radius
        g["nativeParameters"] = []
        for _ in range(r.count(MAX_NATIVE_PARAMETERS)):
            path, floating = r.string(), r.value("B")[0]
            require(floating <= 1, "invalid native parameter type")
            value, = r.value("f" if floating else "i")
            g["nativeParameters"].append({"path": path, "floating": bool(floating), "value": value})
        g["colliders"] = [r.string() for _ in range(r.count(4096))]
        d["groups"].append(g)
    require(r.offset == len(data), "trailing resource data")
    return validate(d)


def read(pathname):
    path = Path(pathname)
    require(path.stat().st_size <= LIMIT, "resource exceeds size limit")
    return decode(path.read_bytes())
