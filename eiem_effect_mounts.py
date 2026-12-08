"""Author Empty dependencies. Mesh targeting and mount ownership stay separate."""
import math
import uuid
import bpy
from mathutils import Matrix, Quaternion, Vector


def eligible(obj):
    return obj.type == 'EMPTY' and not any(obj.get(k) for k in
        ('eff_effect_id', 'eff_effect_node', 'eff_effect_resource', 'eff_identity', 'eff_preview',
         'eff_effect_root', 'eff_source_identity', 'eff_effect_curve_projection'))


def linked_effects(obj):
    """Find effects moved by this author Empty, without treating it as a root."""
    if not obj or not eligible(obj): return []
    result = []
    for root in bpy.context.scene.objects:
        if not root.get('eff_effect_document'): continue
        cfg = root.eff_effect
        if cfg.usage != 'MESH_ATTACHMENT': continue
        current = cfg.mount
        while current and current != cfg.owner:
            if current == obj:
                result.append(root); break
            current = current.parent
    return sorted(result, key=lambda root: root.name)


def chain(root):
    cfg = root.eff_effect
    if not cfg.mount: return []
    result = []; current = cfg.mount
    while current and current != cfg.owner:
        if not eligible(current):
            raise ValueError('挂点及必要父级必须是作者 Empty：' + current.name)
        if current.constraints or current.parent_type != 'OBJECT':
            raise ValueError('挂点暂不支持约束或骨骼父级；请在特效中选择基础骨骼：' + current.name)
        result.append(current); current = current.parent
    return list(reversed(result))


def identity(obj):
    if not obj.get('eff_mount_id'): obj['eff_mount_id'] = uuid.uuid4().hex[:16]
    return obj['eff_mount_id']


def dependencies(roots):
    return set(obj for root in roots for obj in chain(root))


def graphs(roots, animation, basis, *, animation_ids=None):
    by_top = {}
    for root in roots:
        nodes = chain(root)
        if nodes: by_top.setdefault(nodes[0], set()).update(nodes)
    result = {}; scene = bpy.context.scene
    fps = scene.render.fps / scene.render.fps_base
    for top, objects in by_top.items():
        def depth(obj):
            count=0
            while obj.parent: count+=1;obj=obj.parent
            return count
        ordered = sorted(objects, key=lambda o: (depth(o), o.name_full))
        # Public paths mirror the author's names and are stable in the
        # hierarchy declaration and compressed transform-track bindings.
        paths = {}; nodes = []
        for obj in ordered:
            import re
            name = re.sub(r'[/\\:\x00-\x1f]', '_', obj.name).strip() or 'Mount'
            base = (paths[obj.parent] + '/' if obj.parent in paths else '') + name
            path, suffix = base, 2
            while path in paths.values():
                path = base + '_' + str(suffix);suffix += 1
            paths[obj] = path
            matrix = obj.matrix_parent_inverse @ obj.matrix_basis
            p, q, s = (basis.inverted() @ matrix @ basis).decompose()
            if not all(math.isfinite(v) for v in (*p, *q, *s)): raise ValueError('挂点变换包含非有限数值：' + obj.name)
            nodes.append(dict(path=path, label=obj.name, position=list(p),
                              rotation=[q.x,q.y,q.z,q.w], scale=list(s)))
        graph_name = re.sub(r'[^A-Za-z0-9_.-]+', '_', top.name).strip('_.-') or 'Mount'
        used = {entry[0]['id'] for entry in result.values()}
        graph_id, suffix = graph_name, 2
        while graph_id in used:
            graph_id = graph_name + '_' + str(suffix);suffix += 1
        graph = dict(id=graph_id, nodes=nodes, animations=[])
        ids = {c.identity for o in ordered for c in o.eiem_bone_animations if c.enabled}
        if animation_ids is not None:
            ids.intersection_update(animation_ids)
        for group in sorted(ids):
            members = [(o,c) for o,c in animation.bone_group_members(group) if o in objects and c.enabled]
            c = members[0][1]
            duration = (c.end-c.start)/fps
            if duration <= 0: raise ValueError('挂点动画范围无效：' + c.label)
            count = max(2, math.ceil(duration*c.sample_rate)+1); tracks = []
            for obj, member in members:
                if obj.animation_data and (obj.animation_data.drivers or any(not t.mute for t in obj.animation_data.nla_tracks)):
                    raise ValueError('挂点动画请先将驱动器/NLA烘焙为独立 Action：' + obj.name)
                found = animation.bone_curves(obj, member)
                if not found:
                    continue
                saved = obj.matrix_basis.copy(); samples = []
                try:
                    for i in range(count):
                        obj.matrix_basis = saved
                        frame = c.start + (c.end-c.start)*i/(count-1)
                        for curve in found['Transform']:
                            getattr(obj,curve.data_path)[curve.array_index] = curve.evaluate(frame)
                        p,q,s = (basis.inverted() @ obj.matrix_parent_inverse @ obj.matrix_basis @ basis).decompose()
                        q.normalize()
                        values = [*p,q.x,q.y,q.z,q.w,*s]
                        if any(not math.isfinite(v) for v in values):
                            raise ValueError('挂点动画含无效变换：' + obj.name)
                        if min(s) <= 0:
                            raise ValueError('挂点动画缩放必须为正：' + obj.name)
                        if samples and sum(a*b for a,b in zip(samples[-1][3:7],values[3:7]))<0:
                            values[3:7] = [-v for v in values[3:7]]
                        samples.append(values)
                finally: obj.matrix_basis = saved
                tracks.append(dict(path=paths[obj],samples=samples))
            if tracks:
                graph['animations'].append(dict(id=animation.runtime_identity(c),_groupIdentity=group,label=c.label,key=c.hotkey,
                    duration=duration,speed=c.speed,speedVariable=c.speed_variable or None,
                    loop=c.loop,autoplay=c.autoplay,sample_rate=c.sample_rate,sample_count=count,
                    tracks=tracks))
        for obj in ordered: result[obj] = (graph, paths[obj])
    return result


def assemble(roots, rows, animation, basis, *, animation_ids=None):
    table = graphs(roots, animation, basis, animation_ids=animation_ids)
    for root,row in zip(roots,rows):
        if root.eff_effect.mount:
            graph,node = table[root.eff_effect.mount]
            row.update(authorHierarchy=graph, mountNode=node)


def collect_animation_tracks(roots, rows, include_hotkeys=True):
    built = {}
    for root,row in zip(roots,rows):
        graph = row.get('authorHierarchy')
        if not graph: continue
        output = []
        for clip in graph['animations']:
            key = (graph['id'],clip['id'])
            if key not in built:
                built[key] = dict(clip, key=clip['key'] if include_hotkeys else '',
                                  hierarchy=graph['id'])
            output.append(built[key])
        row['_mount_tracks'] = output


def restore(root, row, cache, collection, basis, group_ids=None):
    graph=row.get('authorHierarchy')
    if not graph: return
    key=(graph['id'],root.eff_effect.owner.as_pointer() if root.eff_effect.owner else 0,root.eff_effect.bone)
    if key not in cache:
        nodes={}
        for node in graph['nodes']:
            obj=bpy.data.objects.new(node['label'],None);collection.objects.link(obj)
            obj['eff_mount_id']=node['path'].rsplit('/',1)[-1].removeprefix('N_')
            parent=node['path'].rsplit('/',1)[0] if '/' in node['path'] else ''
            obj.parent=nodes.get(parent,root.eff_effect.owner)
            q=node['rotation'];obj.matrix_basis=basis@Matrix.LocRotScale(Vector(node['position']),Quaternion((q[3],*q[:3])),Vector(node['scale']))@basis.inverted()
            nodes[node['path']]=obj
        from . import eiem_shape_animation as animation
        if group_ids is None:
            group_ids=animation.import_group_ids(collection,[c['id'] for c in graph.get('animations',())])
        for clip in graph.get('animations',()):
            transforms=clip.get('transforms')
            if transforms is None:
                # Older author snapshots stored three independent channels.
                legacy=clip.get('tracks',())
                transforms=[]
                for path in sorted({t['path'] for t in legacy}):
                    channels={t['kind']:t['samples'] for t in legacy if t['path']==path}
                    count=len(next(iter(channels.values())))
                    transforms.append(dict(path=path,samples=[
                        [*channels['Position'][i],*channels['Rotation'][i],*channels['Scale'][i]]
                        for i in range(count)]))
            targets=sorted({t['path'] for t in transforms})
            for path in targets:
                obj=nodes[path];obj.rotation_mode='QUATERNION'
                action=bpy.data.actions.new(clip['label']);obj.animation_data_create();obj.animation_data.action=action
                # Reconstruct editable keys on Blender's timeline from the
                # shared compressed animation resource samples.
                track=next(t for t in transforms if t['path']==path)
                samples=track['samples'];count=len(samples)
                fps=bpy.context.scene.render.fps/bpy.context.scene.render.fps_base
                for i in range(count):
                    sample=samples[i];p=sample[:3];q=sample[3:7];s=sample[7:]
                    obj.matrix_basis=basis@Matrix.LocRotScale(Vector(p),Quaternion((q[3],*q[:3])),Vector(s))@basis.inverted()
                    for prop in ('location','rotation_quaternion','scale'):
                        obj.keyframe_insert(prop,frame=1+clip['duration']*fps*i/(count-1),group='Transform')
                descriptor=animation.current_bone_descriptor(obj)
                settings=dict(label=clip['label'],enabled=True,start=1,end=1+clip['duration']*fps,
                    loop=clip['loop'],autoplay=clip['autoplay'],speed=clip['speed'],sample_rate=clip['sample_rate'],hotkey=clip['key'])
                settings['runtime_id']=clip['id']
                member=animation.append_bone_member(obj,group_ids[clip['id']],descriptor,settings)
                member.speed_variable=clip.get('speedVariable') or ''
                bpy.context.scene.frame_set(bpy.context.scene.frame_current)
        cache[key]=nodes
    root.eff_effect.mount=cache[key][row['mountNode']]
