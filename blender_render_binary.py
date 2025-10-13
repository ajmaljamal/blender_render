import bpy
import sys
import os
import math
import struct
from mathutils import Vector, Euler

argv = sys.argv
argv = argv[argv.index("--") + 1:] if "--" in argv else []

def parse_resolution_from_argv(args, default=(1280, 720)):
    w, h = default
    tail = args[2:]  # after SCENE_FILE and OUTPUT_PATH

    # Allow --width=, --height=
    for a in tail:
        al = a.lower()
        if al.startswith("--width="):
            try: w = int(al.split("=", 1)[1])
            except: pass
        elif al.startswith("--height="):
            try: h = int(al.split("=", 1)[1])
            except: pass

    # Allow --res=WxH and plain "WxH"
    for a in tail:
        al = a.lower()
        if al.startswith("--res="):
            al = al.split("=", 1)[1]
        if "x" in al:
            try:
                w2, h2 = al.lower().split("x", 1)
                w, h = int(w2), int(h2)
                return w, h
            except:
                pass

    # Allow trailing two integers "... 1920 1080"
    if len(tail) >= 2 and tail[-2].isdigit() and tail[-1].isdigit():
        w, h = int(tail[-2]), int(tail[-1])

    return w, h

SCENE_FILE = os.path.abspath(argv[0])
OUTPUT_PATH = os.path.abspath(argv[1]) if len(argv) > 1 else os.path.join(os.path.dirname(SCENE_FILE), "render.png")
RES_W, RES_H = parse_resolution_from_argv(argv)

# ========= Settings you can tweak (kept from your original) =========
USE_CYCLES = True
DEVICE = "CPU"  # "CPU" or "GPU"
UNITY_TO_BLENDER_AXES = True  # convert Unity->Blender axes
FLIP_V = False                  # Unity textures often need V flip
SMOOTH_SHADING = True

# NEW: map Unity intensity to Cycles energy (empirical, tweak as needed)
LIGHT_INTENSITY_SCALE = {
    'SUN':   5.0,    # Unity 1.0 sun ≈ Cycles sun energy 5
    'POINT': 1000.0, # Unity 1.0 point ≈ ~1000 W in Cycles
    'SPOT':  1000.0, # Similar to point; spot cone concentrates light
    'AREA':  500.0,
}

# ========= Helpers (kept compatible with your previous logic) =========
def unity_to_blender_tuple(x, y, z):
    # Your original code uses (x, z, y) mapping
    if not UNITY_TO_BLENDER_AXES:
        return (x, y, z)
    return (x, z, y)

def unity_to_blender_pos_dict(v):
    # Accept dicts {x,y,z} if needed by lights/cameras
    return unity_to_blender_tuple(v["x"], v["y"], v["z"])

def unity_to_blender_rot(rot):
    # Your rotation swizzle (kept intact)
    rx = 90 - rot["x"]
    ry = -rot["z"]
    rz = -rot["y"]
    return Euler((math.radians(rx), math.radians(ry), math.radians(rz)), 'XYZ')

def ensure_scene_clean():
    bpy.ops.wm.read_factory_settings(use_empty=True)

def configure_render(output_path, res_w=1280, res_h=720):
    sce = bpy.context.scene
    if USE_CYCLES:
        sce.render.engine = 'CYCLES'
        sce.cycles.device = DEVICE
        sce.cycles.samples = 64
        sce.cycles.max_bounces = 16
        sce.cycles.diffuse_bounces = 8
        sce.cycles.glossy_bounces = 8
        sce.cycles.transmission_bounces = 8
        sce.cycles.transparent_max_bounces = 16
        sce.cycles.use_denoising = True
    else:
        sce.render.engine = 'BLENDER_EEVEE'

    sce.render.image_settings.file_format = 'PNG'
    sce.render.resolution_x = int(res_w)
    sce.render.resolution_y = int(res_h)
    sce.render.resolution_percentage = 100
    sce.render.filepath = output_path


# ========= Binary reader for .scnbin =========
def _read_u8(f):  return f.read(1)[0]
def _read_u16(f): return int.from_bytes(f.read(2), 'little')
def _read_u32(f): return int.from_bytes(f.read(4), 'little')
def _read_f32(f): return struct.unpack('<f', f.read(4))[0]

def _read_str(f):
    n = _read_u16(f)
    if n == 0: return ""
    return f.read(n).decode('utf-8')

def _is_gzip(path):
    with open(path, 'rb') as rf:
        h = rf.read(2)
    return len(h) == 2 and h[0] == 0x1F and h[1] == 0x8B

def _open_maybe_gzip(path):
    if _is_gzip(path):
        import gzip
        return gzip.open(path, 'rb')
    return open(path, 'rb')

def disable_world_emission_and_neutral_tone():
    # World emits light by default; set it to 0 so lamps matter.
    world = bpy.context.scene.world or bpy.data.worlds.new("World")
    bpy.context.scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    bg = nt.nodes.get("Background") or nt.nodes.new("ShaderNodeBackground")
    bg.inputs["Strength"].default_value = 0.0  # no ambient light

    # Optional: make color management neutral so intensity changes are obvious
    view = bpy.context.scene.view_settings
    view.exposure = 0.0
    view.gamma = 1.0

def setup_world_sky():
    world = bpy.context.scene.world or bpy.data.worlds.new("World")
    bpy.context.scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    bg = nt.nodes.get("Background") or nt.nodes.new("ShaderNodeBackground")
    bg.inputs["Strength"].default_value = 2.0   # brighter sky
    bg.inputs["Color"].default_value = (0.9, 0.9, 1.0, 1.0)  # bluish daylight



def load_scene_binary(path):
    items = []
    cameras = []
    lights = []

    with _open_maybe_gzip(path) as f:
        magic = f.read(4)
        if magic != b'SCNB':
            raise RuntimeError("Not a SCNB file (magic mismatch).")
        version = _read_u16(f)  # = 1
        _has_item_color = version >= 2
        _header_flags = _read_u8(f)  # bit0 may indicate gzip in writer (hint only)

        item_count  = _read_u32(f)
        camera_count= _read_u32(f)
        light_count = _read_u32(f)

        # ---- Items (meshes) ----
        for _ in range(item_count):
            name = _read_str(f)
            tex_rel = _read_str(f)
            flags = _read_u8(f)

            if _has_item_color:
                baseColor = (_read_f32(f), _read_f32(f), _read_f32(f), _read_f32(f))
            else:
                baseColor = (1.0, 1.0, 1.0, 1.0)

            # NEW (version >=3)
            metallic = 0.0
            smoothness = 0.5
            pbrTexRel = ""
            pbrFlags = 0
            if version >= 3:
                metallic = _read_f32(f)
                smoothness = _read_f32(f)
                pbrTexRel = _read_str(f)
                pbrFlags = _read_u8(f)



            albedoST = (1.0, 1.0, 0.0, 0.0)
            pbrST    = (1.0, 1.0, 0.0, 0.0)
            if version >= 4:
                albedoST = (_read_f32(f), _read_f32(f), _read_f32(f), _read_f32(f))
                pbrST    = (_read_f32(f), _read_f32(f), _read_f32(f), _read_f32(f))

            emissiveFlags = 0
            emCol = (0.0, 0.0, 0.0, 1.0)
            emStrength = 0.0
            emTexRel = ""

            if version >= 5:
                emissiveFlags = _read_u8(f)
                emCol = (_read_f32(f), _read_f32(f), _read_f32(f), _read_f32(f))
                emStrength = _read_f32(f)
                emTexRel = _read_str(f)

            quantized = (flags & 1) != 0
            has_uv    = (flags & 2) != 0
            idx32     = (flags & 4) != 0

            # Quantization params
            if quantized:
                posMin = (_read_f32(f), _read_f32(f), _read_f32(f))
                posExt = (_read_f32(f), _read_f32(f), _read_f32(f))
                if has_uv:
                    uvMin = (_read_f32(f), _read_f32(f))
                    uvExt = (_read_f32(f), _read_f32(f))

            vcount = _read_u32(f)

            # Positions
            positions = []
            if quantized:
                # read Int16 triplets and dequantize to float
                raw = f.read(2 * 3 * vcount)
                it = struct.iter_unpack('<hhh', raw)
                inv = (
                    (1.0/32767.0) * posExt[0],
                    (1.0/32767.0) * posExt[1],
                    (1.0/32767.0) * posExt[2],
                )
                for (qx, qy, qz) in it:
                    x = posMin[0] + qx * inv[0]
                    y = posMin[1] + qy * inv[1]
                    z = posMin[2] + qz * inv[2]
                    positions.append((x, y, z))
            else:
                raw = f.read(4 * 3 * vcount)
                it = struct.iter_unpack('<fff', raw)
                positions = [t for t in it]

            # UVs
            uvs = None
            if has_uv:
                if quantized:
                    raw = f.read(2 * 2 * vcount)
                    it = struct.iter_unpack('<hh', raw)
                    invu = (1.0/32767.0) * uvExt[0]
                    invv = (1.0/32767.0) * uvExt[1]
                    uvs = []
                    for (qu, qv) in it:
                        u = uvMin[0] + qu * invu
                        v = uvMin[1] + qv * invv
                        uvs.append((u, v))
                else:
                    raw = f.read(4 * 2 * vcount)
                    it = struct.iter_unpack('<ff', raw)
                    uvs = [t for t in it]

            icount = _read_u32(f)
            if idx32:
                raw = f.read(4 * icount)
                indices = list(struct.iter_unpack('<I', raw))
                indices = [i[0] for i in indices]
            else:
                raw = f.read(2 * icount)
                indices = list(struct.iter_unpack('<H', raw))
                indices = [i[0] for i in indices]

            items.append({
                "name": name,
                "texture": tex_rel if tex_rel else None,
                "positions": positions,
                "uvs": uvs,
                "indices": indices,
                "baseColor": baseColor,  # NEW.
                "metallic": metallic,
                "smoothness": smoothness,
                "pbrTexRel": pbrTexRel if pbrTexRel else None,
                "pbrFlags": pbrFlags,
                "albedoST": albedoST,
                "pbrST":    pbrST,
                "emissiveFlags": emissiveFlags,
                "emissionColor": emCol,
                "emissionStrength": emStrength,
                "emissionTexRel": emTexRel if emTexRel else None,
            })

        # ---- Cameras ----
        for _ in range(camera_count):
            name = _read_str(f)
            pos = (_read_f32(f), _read_f32(f), _read_f32(f))
            rot = (_read_f32(f), _read_f32(f), _read_f32(f))  # degrees
            fwd = (_read_f32(f), _read_f32(f), _read_f32(f))
            proj_byte = _read_u8(f)  # 0=Perspective,1=Orthographic
            fov = _read_f32(f)
            ortho_size = _read_f32(f)
            near = _read_f32(f)
            far  = _read_f32(f)
            aspect = _read_f32(f)
            cameras.append({
                "name": name,
                "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
                "rotation": {"x": rot[0], "y": rot[1], "z": rot[2]},
                "projection": "ORTHO" if proj_byte == 1 else "PERSP",
                "fov": fov,
                "orthoSize": ortho_size,
                "near": near,
                "far": far,
                "aspect": aspect
            })

        # ---- Lights ----
        for _ in range(light_count):
            name = _read_str(f)
            ltype = _read_u8(f)  # 0 Sun, 1 Point, 2 Spot, 3 Area
            pos = (_read_f32(f), _read_f32(f), _read_f32(f))
            rot = (_read_f32(f), _read_f32(f), _read_f32(f))
            direction = (_read_f32(f), _read_f32(f), _read_f32(f))
            intensity = _read_f32(f)
            color = (_read_f32(f), _read_f32(f), _read_f32(f), _read_f32(f))
            rng = _read_f32(f)
            spot = _read_f32(f)
            shadows = _read_u8(f) != 0
            shad_str = _read_f32(f)
            lights.append({
                "name": name,
                "type": ltype,
                "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
                "rotation": {"x": rot[0], "y": rot[1], "z": rot[2]},
                "direction": {"x": direction[0], "y": direction[1], "z": direction[2]},
                "intensity": intensity,
                "color": color,
                "range": rng,
                "spotAngle": spot,
                "shadows": shadows,
                "shadowStrength": shad_str
            })

    return {"items": items, "cameras": cameras, "lights": lights}

# ========= Builders (from binary data) =========
def build_mesh_item_bin(item, base_dir):
    name = item["name"]
    positions = item["positions"]      # list of (x,y,z)
    uvs       = item["uvs"]            # list of (u,v) or None
    indices   = item["indices"]        # flat triangle indices
    tex_rel   = item["texture"]

    # Create mesh + object
    mesh = bpy.data.meshes.new(name + "_Mesh")
    obj  = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    # ---- geometry ----
    verts = [unity_to_blender_tuple(x, y, z) for (x, y, z) in positions]

    # faces: indices are triangles
    if len(indices) % 3 != 0:
        raise RuntimeError("Index buffer is not a multiple of 3.")
    faces = [(indices[i], indices[i+1], indices[i+2]) for i in range(0, len(indices), 3)]

    mesh.from_pydata(verts, [], faces)
    mesh.update(calc_edges=True, calc_edges_loose=True)

    # ---- UVs ----
    if uvs:
        if not mesh.uv_layers:
            mesh.uv_layers.new(name="UVMap")
        uv_layer = mesh.uv_layers.active.data
        # UVs are per-vertex; assign per-loop using loop.vertex_index
        for li, loop in enumerate(mesh.loops):
            u, v = uvs[loop.vertex_index]
            if FLIP_V:
                v = 1.0 - v
            uv_layer[li].uv = (u, v)

    # ---- material & texture ----
    # ---- material & texture & color ----
    mat = bpy.data.materials.new(name + "_Mat")
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = nt.nodes.get("Principled BSDF")

    # Base color from exporter
    cr, cg, cb, ca = item.get("baseColor", (1.0, 1.0, 1.0, 1.0))

    tex_rel = item.get("texture", None)
    if tex_rel:
        tex_path = tex_rel if os.path.isabs(tex_rel) else os.path.join(base_dir, tex_rel)
    else:
        tex_path = None

    if tex_path and os.path.exists(tex_path):
        tex_node = nt.nodes.new("ShaderNodeTexImage")
        tex_node.image = bpy.data.images.load(tex_path)

        # UV input with tiling/offset
        uv_node = nt.nodes.new("ShaderNodeUVMap")
        uv_node.from_instancer = False
        uv_node.uv_map = mesh.uv_layers[0].name if mesh.uv_layers else ""

        map_node = nt.nodes.new("ShaderNodeMapping")
        map_node.inputs["Scale"].default_value[0] = item.get("albedoST", (1,1,0,0))[0]
        map_node.inputs["Scale"].default_value[1] = item.get("albedoST", (1,1,0,0))[1]
        map_node.inputs["Location"].default_value[0] = item.get("albedoST", (1,1,0,0))[2]
        # Note: Blender’s V is opposite of Unity if you also FLIP_V on UVs.
        # If you keep FLIP_V=True above, offsets usually look correct.
        map_node.inputs["Location"].default_value[1] = item.get("albedoST", (1,1,0,0))[3]
        nt.links.new(uv_node.outputs["UV"], map_node.inputs["Vector"])
        nt.links.new(map_node.outputs["Vector"], tex_node.inputs["Vector"])

        rgb_node = nt.nodes.new("ShaderNodeRGB")
        rgb_node.outputs[0].default_value = (cr, cg, cb, 1.0)

        mix_node = nt.nodes.new("ShaderNodeMixRGB")
        mix_node.blend_type = 'MULTIPLY'
        mix_node.inputs['Fac'].default_value = 1.0

        # Image Color * RGB Color -> BSDF Base Color
        nt.links.new(tex_node.outputs["Color"], mix_node.inputs['Color1'])
        nt.links.new(rgb_node.outputs["Color"], mix_node.inputs['Color2'])
        nt.links.new(mix_node.outputs['Color'], bsdf.inputs["Base Color"])

        # If you want to respect texture alpha for cutouts:
        if "Alpha" in tex_node.outputs and "Alpha" in bsdf.inputs:
            nt.links.new(tex_node.outputs["Alpha"], bsdf.inputs["Alpha"])
    else:
        # No texture → pure color
        bc = bsdf.inputs["Base Color"].default_value
        bc[0], bc[1], bc[2], bc[3] = cr, cg, cb, 1.0
        if "Alpha" in bsdf.inputs:
            bsdf.inputs["Alpha"].default_value = ca

    # --- PBR: Metallic & Roughness from scalars or texture ---
    met_scalar = float(item.get("metallic", 0.0))
    sm_scalar  = float(item.get("smoothness", 0.5))
    rough_scalar = max(0.0, min(1.0, 1.0 - sm_scalar))

    bsdf.inputs["Metallic"].default_value  = met_scalar
    bsdf.inputs["Roughness"].default_value = rough_scalar

    pbrTexRel = item.get("pbrTexRel", None)
    pbrFlags  = int(item.get("pbrFlags", 0)) if item.get("pbrFlags", None) is not None else 0

    if pbrTexRel:
        pbr_path = pbrTexRel if os.path.isabs(pbrTexRel) else os.path.join(base_dir, pbrTexRel)
        if os.path.exists(pbr_path):
            pbr_img = nt.nodes.new("ShaderNodeTexImage")
            pbr_img.image = bpy.data.images.load(pbr_path)

            # Separate RGBA for channel routing
            sep = nt.nodes.new("ShaderNodeSeparateRGB")
            nt.links.new(pbr_img.outputs["Color"], sep.inputs["Image"])

            # Invert node for converting Smoothness->Roughness when needed
            inv = nt.nodes.new("ShaderNodeInvert")

            if (pbrFlags & 2) != 0:
                # Texture is a Roughness map directly
                nt.links.new(pbr_img.outputs["Color"], bsdf.inputs["Roughness"])
            else:
                # Assume MetallicGloss (Unity Standard/URP): Smoothness in Alpha channel
                # Use RGB for Metallic (take R channel as a proxy; many packs store grayscale in R)
                nt.links.new(sep.outputs["R"], bsdf.inputs["Metallic"])

                # Smoothness (A) -> Invert -> Roughness
                # If the image has an Alpha socket exposed, prefer that. If not, use G as fallback.
                # Many MetallicGloss PNGs load with alpha; if not, consider Separate RGBA node instead.
                # Try using pbr_img.outputs["Alpha"] if available
                if "Alpha" in pbr_img.outputs:
                    nt.links.new(pbr_img.outputs["Alpha"], inv.inputs["Color"])
                else:
                    # Fallback to green as an approximation
                    nt.links.new(sep.outputs["G"], inv.inputs["Color"])

                nt.links.new(inv.outputs["Color"], bsdf.inputs["Roughness"])
    # Subtle defaults
    # bsdf.inputs["Roughness"].default_value = 0.45
    # if "Specular" in bsdf.inputs:
    #     bsdf.inputs["Specular"].default_value = 0.5

    # --- Emission hookup (if any) ---
    em_flags = int(item.get("emissiveFlags", 0) or 0)
    if (em_flags & 1) != 0:  # isEmissive
        er, eg, eb, ea = item.get("emissionColor", (1,1,1,1))
        estr = float(item.get("emissionStrength", 1.0))

        emit = nt.nodes.new("ShaderNodeEmission")
        emit.inputs["Color"].default_value = (er, eg, eb, 1.0)
        emit.inputs["Strength"].default_value = max(0.0, estr)

        # Optional emission texture
        em_tex_rel = item.get("emissionTexRel", None)
        used_em_tex = False
        if em_tex_rel:
            em_path = em_tex_rel if os.path.isabs(em_tex_rel) else os.path.join(base_dir, em_tex_rel)
            if os.path.exists(em_path):
                em_tex = nt.nodes.new("ShaderNodeTexImage")
                em_tex.image = bpy.data.images.load(em_path)

                # if you want tiling later, insert Mapping/UV nodes here
                nt.links.new(em_tex.outputs["Color"], emit.inputs["Color"])
                used_em_tex = True

        # If no emission map but 'useAlbedoIfNoMap' set, reuse the albedo color chain
        if not used_em_tex and (em_flags & 2) != 0:
            # Try to reuse the color going into BSDF Base Color.
            # If you used mix_node earlier, connect its output; else connect BSDF Base Color directly.
            if 'mix_node' in locals():
                nt.links.new(mix_node.outputs["Color"], emit.inputs["Color"])
            else:
                # fallback: use the scalar base color already set on the BSDF
                pass

        # Combine with the BSDF: Add Shader
        out = nt.nodes.get("Material Output")
        add = nt.nodes.new("ShaderNodeAddShader")

        # The default node setup connects BSDF -> Output.Surf; break and rewire:
        for link in list(nt.links):
            if link.to_node == out and link.to_socket.name == "Surface":
                nt.links.remove(link)

        nt.links.new(bsdf.outputs["BSDF"], add.inputs[0])
        nt.links.new(emit.outputs["Emission"], add.inputs[1])
        nt.links.new(add.outputs["Shader"], out.inputs["Surface"])

    if len(obj.data.materials) == 0:
        obj.data.materials.append(mat)
    else:
        obj.data.materials[0] = mat


    # ---- shading ----
    if SMOOTH_SHADING and len(mesh.polygons):
        for p in mesh.polygons:
            p.use_smooth = True
    if hasattr(mesh, "use_auto_smooth"):
        mesh.use_auto_smooth = True
        mesh.auto_smooth_angle = 1.0472  # ~60°

    return obj

def add_camera_from_bin(cam):
    loc = unity_to_blender_pos_dict(cam["position"])
    rot = unity_to_blender_rot(cam["rotation"])
    bpy.ops.object.camera_add(location=loc)
    bcam = bpy.context.object
    bcam.rotation_euler = rot

    # Projection
    if cam["projection"] == "ORTHO":
        bcam.data.type = 'ORTHO'
        bcam.data.ortho_scale = max(0.01, cam.get("orthoSize", 10.0))
        aspect = float(cam.get("aspect", 1.7777778))  # fall back to 16:9 if missing
        ortho_size = float(cam.get("orthoSize", 5.0))
        bcam.data.ortho_scale = 2.0 * ortho_size * aspect
    else:
        bcam.data.type = 'PERSP'
        fov_deg = float(cam.get("fov", 50.0))  # Unity vertical FOV (degrees)
        # Tell Blender to fit vertically, then set vertical FOV directly
        bcam.data.sensor_fit = 'VERTICAL'
        bcam.data.angle_y = math.radians(fov_deg)

    bcam.data.clip_start = max(0.001, cam.get("near", 0.01))
    bcam.data.clip_end   = max(bcam.data.clip_start + 0.001, cam.get("far", 1000.0))
    bpy.context.scene.camera = bcam



def add_lights_from_bin(lights):
    for l in lights:
        # Position
        loc = unity_to_blender_pos_dict(l["position"])

        # Map type
        tmap = {0: 'SUN', 1: 'POINT', 2: 'SPOT', 3: 'AREA'}
        ltype = tmap.get(l["type"], 'POINT')

        # Create light
        bpy.ops.object.light_add(type=ltype, location=loc)
        lobj = bpy.context.object
        data = lobj.data

        # --- Orientation from forward vector ---
        # Unity forward (+Z) -> Blender expects local -Z to "look at" target
        fwd_u = l["direction"]
        fwd_b = Vector(unity_to_blender_tuple(fwd_u["x"], fwd_u["y"], fwd_u["z"]))
        if fwd_b.length > 1e-6:
            fwd_b.normalize()
            quat = fwd_b.to_track_quat('-Z', 'Y')  # track -Z, keep +Y as up
            lobj.rotation_euler = quat.to_euler('XYZ')
            
        # (If a light is purely positional like POINT, rotation has no visual effect.)

        # ----- Common properties -----
        # data.energy = l.get("intensity", 1000.0)

          # ---- Intensity mapping (NEW) ----
        u_int = float(l.get("intensity", 1.0))
        scale = LIGHT_INTENSITY_SCALE.get(ltype, 1000.0)
        data.energy = u_int * scale

        r, g, b, a = l.get("color", (1,1,1,1))
        data.color = (r, g, b)

        if ltype in ('POINT', 'SPOT'):
            # Blender uses "cutoff_distance" only for Eevee; harmless to set.
            if hasattr(data, "cutoff_distance"):
                data.cutoff_distance = l.get("range", 25.0)

        if ltype == 'SPOT':
            data.spot_size = math.radians(l.get("spotAngle", 30.0))

        data.use_shadow = bool(l.get("shadows", False))




# ========= Build the scene =========
ensure_scene_clean()
disable_world_emission_and_neutral_tone()
setup_world_sky()


# Load binary scene (auto-detects gzip)
scene = load_scene_binary(SCENE_FILE)
base_dir = os.path.dirname(SCENE_FILE)

objs = []
for item in scene["items"]:
    objs.append(build_mesh_item_bin(item, base_dir))

# Optional: first exported camera, if any
if scene["cameras"]:
    add_camera_from_bin(scene["cameras"][0])

# Optional: add exported lights
if scene["lights"]:
    add_lights_from_bin(scene["lights"])

# after loading scene and before configure_render(...)
if scene["cameras"]:
    a = scene["cameras"][0].get("aspect", None)
    if a and RES_W and RES_H:
        # keep the larger dimension and fix the other to match aspect
        if RES_W / RES_H > a:
            RES_W = int(round(RES_H * a))
        else:
            RES_H = int(round(RES_W / a))


configure_render(OUTPUT_PATH,RES_W, RES_H)

# Render still
bpy.ops.render.render(write_still=True)

# Save .blend near the export (same behavior you used before)
blend_out = os.path.join(base_dir, "scene.blend")
bpy.ops.wm.save_as_mainfile(filepath=blend_out)
