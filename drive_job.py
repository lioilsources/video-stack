#!/usr/bin/env python3
"""drive_job.py — "Rozhýbat podle videa": pohyb z videa uživatele na obrázek.

    ./drive_job.py prep <job>      fáze pose: ořez, kostra, kontrola, fit → chains/<job>.json

serve.py přijme video (PUT /v1/video/drives/<sha256>) a job s klíčem `drive`,
zapíše chains/<job>.drive.json a worker pustí tenhle skript před chain.py.
Výstup je obyčejný manifest s control beaty nad kostrou drive/tmp/<job>_pose.webm,
takže render, slepení, RIFE i --resume jsou stávající cesta chain.py.

Postup (docs v README, sekce „Podle videa"):
1. ffmpeg: úsek [start, start+seconds], 16 fps, bez zvuku, vepsaný (contain)
   do rozlišení renderu — nic z postavy se neořízne; zvuk úseku zvlášť.
2. Sapiens2 na klipu i na zdrojovém obrázku (jeden graf ComfyUI), body jako JSON.
3. Hlavní osoba v každém snímku (největší, u středu, bez skákání mezi lidmi).
4. Kontrola: podíl snímků s viditelným trupem; pod MIN_TORSO chyba dřív,
   než se pálí minuty GPU.
5. Fit: kotvy (krk, střed boků, ramena) ze zdroje a z první vteřiny klipu →
   měřítko a posun bodů; kostra se kreslí až z posunutých bodů.
6. Kostra se na konci doplní držením posledního snímku, aby žádný beat nechtěl
   víc snímků, než má.

Čisté funkce (beat_plan, anchors, track, fit_transform, probe_meta, sweep) nepotřebují
GPU ani ComfyUI a testuje je tests/test_drive.py.
"""
import glob, hashlib, json, math, os, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
DRIVES = os.path.join(HERE, "drives")
DRIVE_TMP = os.path.join(HERE, "drive", "tmp")
CHAINS = os.path.join(HERE, "chains")

FPS = 16
BEAT_MAX = 81           # Wan: max snímků na segment
CROSSFADE = 6           # jako tance (scenes/*.json s control)
MIN_LAST = 21           # kratší poslední beat Wan kreslí nejistě; doplní se kostrou
MIN_SECONDS = 2.0
MAX_SECONDS = 10.0      # první verze; definitivně podle měření (plán §10.3)
MAX_UPLOAD_MB = 90      # tunel Cloudflare pustí tělo do 100 MB
MAX_SOURCE_SECONDS = 120
MIN_TORSO = 0.7         # podíl snímků s trupem, pod tím job skončí chybou
TTL_DAYS = 7            # nahraná videa a mezivýsledky po posledním použití
SEC_POSE = 90           # ořez + Sapiens2 na ~160 snímcích + fit (odhad, M0 upřesní)
SEC_CONTROL_BEAT = 190  # VACE control beat 165–205 s (reports/phase4_identity.md)
SEC_RIFE_BEAT = 25
EXTS = {"mov": ".mp4", "mp4": ".mp4", "m4a": ".mp4", "3gp": ".mp4", "webm": ".webm", "matroska": ".webm"}

# Prompt control beatu: pohyb určuje kostra, text jen drží vzhled a scénu.
# Bez `photorealistic` — obrázek může být anime (jako CUSTOM_TPL v serve.py).
DRIVE_PROMPT = "the person moves exactly along the reference motion, same face, same clothes, same background"
DRIVE_TPL = {
    "length": BEAT_MAX, "fps": FPS, "crf": 18, "transition": "slices", "crossfade": CROSSFADE, "bands": 12,
    "style_tail": ", static camera, natural smooth body movement, highly detailed",
    "negative": "blurry, low quality, watermark, text, distorted face, extra fingers, bad anatomy, "
                "extra limbs, morphing",
    "colormatch": {"method": "mkl", "strength": 0.6},
}

# Kotvy fitu jako indexy bodů OpenPose (pose_keypoints_2d, trojice x, y, jistota).
# Sapiens2Pose je vrací v pixelech plátna; body s jistotou pod KP_MIN se berou
# jako nevidět (stejný práh kreslí i Sapiens2DrawPose).
KP = {"neck": 1, "rsho": 2, "lsho": 5, "rhip": 8, "lhip": 11}
KP_MIN = 0.3
PARTS = ("pose_keypoints_2d", "foot_keypoints_2d", "face_keypoints_2d",
         "hand_right_keypoints_2d", "hand_left_keypoints_2d")


def die(msg):
    sys.exit("drive_job.py: " + msg)


# ---------------------------------------------------------------- čisté funkce

def limits():
    """Meze pro katalog (GET /v1/video/scenes → drive)."""
    per5 = (SEC_CONTROL_BEAT + SEC_RIFE_BEAT) * 5 * FPS / (BEAT_MAX - CROSSFADE) / 60
    return {"min_seconds": MIN_SECONDS, "max_seconds": MAX_SECONDS, "max_upload_mb": MAX_UPLOAD_MB,
            "max_source_seconds": MAX_SOURCE_SECONDS, "minutes_base": max(1, round(SEC_POSE / 60)),
            "minutes_per_5s": max(1, round(per5)), "audio": True}


def frames_for(seconds):
    return int(round(seconds * FPS)) + 1


def beat_plan(seconds, k=CROSSFADE, maxlen=BEAT_MAX, min_last=MIN_LAST):
    """Délky beatů (4n+1) pokrývající úsek: první plné 81, poslední zkrácený.
    Sousední beaty se překrývají o k snímků (přejížďka), takže N beatů dá
    sum(L) − k·(N−1) snímků. Vrací (délky, snímků kostry potřeba)."""
    need = frames_for(seconds)
    if need <= maxlen:
        L = max(min_last, 4 * math.ceil((need - 1) / 4) + 1)
        return [L], L
    lens, have = [maxlen], maxlen
    while have < need:
        rest = need - have + k
        L = min(maxlen, max(min_last, 4 * math.ceil((rest - 1) / 4) + 1))
        lens.append(L)
        have += L - k
    return lens, have


def minutes_est(beats):
    return max(1, math.ceil((SEC_POSE + beats * (SEC_CONTROL_BEAT + SEC_RIFE_BEAT)) / 60))


def anchors(person):
    """Kotvy osoby (položka people[] z POSE_KEYPOINT) → {jméno: (x, y)}."""
    k = (person or {}).get("pose_keypoints_2d") or []
    out = {}
    for name, i in KP.items():
        if 3 * i + 2 < len(k) and k[3 * i + 2] >= KP_MIN:
            out[name] = (float(k[3 * i]), float(k[3 * i + 1]))
    return out


def bbox(person):
    """Obdélník viditelných bodů těla (x0, y0, x1, y1), nebo None."""
    k = (person or {}).get("pose_keypoints_2d") or []
    pts = [(k[i], k[i + 1]) for i in range(0, len(k) - 2, 3) if k[i + 2] >= KP_MIN]
    if len(pts) < 2:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def pick_person(frame, prev=None):
    """Hlavní osoba snímku: největší a nejblíž středu; s předchozím výběrem
    (střed x, y) vyhrává ta nejbližší k němu, ať výběr mezi snímky neskáče.
    První verze slibuje jedno video = jedna osoba (plán §4.2)."""
    W, H = frame.get("canvas_width") or 1, frame.get("canvas_height") or 1
    best, score = None, -1.0
    for p in frame.get("people") or []:
        b = bbox(p)
        if not b:
            continue
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        size = (b[2] - b[0]) * (b[3] - b[1]) / (W * H)
        if prev:
            sc = size / (1 + 5 * math.hypot((cx - prev[0]) / W, (cy - prev[1]) / H))
        else:
            sc = size * (1 - abs(cx / W - 0.5))
        if sc > score:
            best, score = p, sc
    return best


def track(frames):
    """Hlavní osoba v každém snímku klipu (None, kde nikdo není)."""
    out, prev = [], None
    for f in frames:
        p = pick_person(f, prev)
        b = bbox(p)
        if b:
            prev = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
        out.append(p)
    return out


def center(person):
    """Střed trupu: střed boků, jinak krk (záběr do pasu), jinak None."""
    a = anchors(person)
    return _mid(a, "lhip", "rhip") or a.get("neck")


def drift(people, window=FPS):
    """Posun (dx, dy) pro každý snímek, který odečte pomalý pohyb postavy:
    chůzi napříč záběrem a pohyb kamery. Rychlé pohyby (tanec, výskok) zůstanou.
    Pomalý pohyb = klouzavý průměr středu trupu přes ~1 s; snímky bez trupu
    převezmou posun souseda. Bez toho postava po fitu (zvětšení obvykle 2–3×)
    z obrazu vyjede."""
    cs = [center(p) for p in people]
    known = [i for i, c in enumerate(cs) if c]
    if not known:
        return [(0.0, 0.0)] * len(people)
    for i in range(len(cs)):                       # díry: nejbližší známý střed
        if not cs[i]:
            cs[i] = cs[min(known, key=lambda j: abs(j - i))]
    half = window // 2
    smooth = []
    for i in range(len(cs)):
        seg = cs[max(0, i - half):i + half + 1]
        smooth.append((sum(c[0] for c in seg) / len(seg), sum(c[1] for c in seg) / len(seg)))
    ref = smooth[min(len(smooth) - 1, half)]
    return [(ref[0] - x, ref[1] - y) for x, y in smooth]


def moved(person, s, tx, ty):
    """Kopie osoby s body posunutými na s·p + (tx, ty); nevidět body (jistota 0) zůstanou nulové."""
    out = {}
    for part in PARTS:
        k = list((person or {}).get(part) or [])
        for i in range(0, len(k) - 2, 3):
            if k[i + 2] > 0:
                k[i], k[i + 1] = s * k[i] + tx, s * k[i + 1] + ty
        out[part] = k
    return out


def torso(a):
    """Trup je vidět: krk a aspoň jedno rameno (funguje i u záběru do pasu)."""
    return "neck" in a and ("rsho" in a or "lsho" in a)


def _mid(a, l, r):
    if l in a and r in a:
        return ((a[l][0] + a[r][0]) / 2, (a[l][1] + a[r][1]) / 2)
    return a.get(l) or a.get(r)


def _dist(p, q):
    return math.hypot(p[0] - q[0], p[1] - q[1])


def median_anchors(frames):
    """Medián každého bodu přes snímky, kde je vidět (první vteřina klipu)."""
    out = {}
    for name in KP:
        xs = sorted(f[name][0] for f in frames if name in f)
        ys = sorted(f[name][1] for f in frames if name in f)
        if xs:
            out[name] = (xs[len(xs) // 2], ys[len(ys) // 2])
    return out


def fit_transform(img, drv):
    """Kotvy obrázku a klipu → (měřítko, tx, ty, režim): bod klipu p se posune na
    s·p + (tx, ty). Režim "torso" = délka krk→střed boků a srovnání středu boků;
    "shoulders" (obrázek do pasu, boky nejsou vidět) = šířka ramen a krk, nohy
    kostry vyjedou z rámu; "none" = beze změny (kotvy chybí)."""
    hi, hd = _mid(img, "lhip", "rhip"), _mid(drv, "lhip", "rhip")
    if "neck" in img and "neck" in drv and hi and hd:
        ti, td = _dist(img["neck"], hi), _dist(drv["neck"], hd)
        if ti > 4 and td > 4:
            s = min(max(ti / td, 0.3), 3.0)
            return s, hi[0] - s * hd[0], hi[1] - s * hd[1], "torso"
    if all(k in img and k in drv for k in ("neck", "lsho", "rsho")):
        wi, wd = _dist(img["lsho"], img["rsho"]), _dist(drv["lsho"], drv["rsho"])
        if wi > 4 and wd > 4:
            s = min(max(wi / wd, 0.3), 3.0)
            return s, img["neck"][0] - s * drv["neck"][0], img["neck"][1] - s * drv["neck"][1], "shoulders"
    return 1.0, 0.0, 0.0, "none"


def probe_meta(ffprobe_json):
    """Výstup `ffprobe -show_format -show_streams -of json` → metadata videa,
    nebo ValueError s důvodem (415 = není video, 422 = délka mimo meze)."""
    d = ffprobe_json
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        raise ValueError(415, "soubor není video")
    fmt = (d.get("format", {}).get("format_name") or "").split(",")
    ext = next((EXTS[f] for f in fmt if f in EXTS), None)
    if not ext:
        raise ValueError(415, "nepodporovaný formát %s (čekám MP4, MOV nebo WebM)" % ",".join(fmt))
    try:
        seconds = float(d.get("format", {}).get("duration") or v.get("duration"))
    except (TypeError, ValueError):
        raise ValueError(415, "video nemá délku")
    if seconds < MIN_SECONDS:
        raise ValueError(422, "video je kratší než %g s" % MIN_SECONDS)
    if seconds > MAX_SOURCE_SECONDS + 0.5:
        raise ValueError(422, "video je delší než %d s — zkrať ho ve Fotkách" % MAX_SOURCE_SECONDS)
    num, _, den = (v.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = 0
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(sd["rotation"])
    rot = rot or int((v.get("tags") or {}).get("rotate", 0) or 0)
    if abs(rot) % 180 == 90:
        w, h = h, w
    audio = any(s.get("codec_type") == "audio" for s in d.get("streams", []))
    return {"seconds": round(seconds, 3), "fps": round(fps, 2), "width": w, "height": h,
            "audio": audio, "ext": ext}


def check_job(body, meta):
    """Pole jobu s `drive` proti metadatům videa → (start, seconds, audio), nebo ValueError(text)."""
    start = body.get("start", 0)
    if not isinstance(start, (int, float)) or start < 0:
        raise ValueError("start: čekám sekundy ≥ 0")
    if start >= meta["seconds"] - MIN_SECONDS + 0.01:
        raise ValueError("start %.1f s: do konce videa (%.1f s) nezbývá %g s" % (start, meta["seconds"], MIN_SECONDS))
    seconds = body.get("seconds")
    if seconds is None:
        seconds = min(MAX_SECONDS, meta["seconds"] - start)
    if not isinstance(seconds, (int, float)) or not MIN_SECONDS <= seconds <= MAX_SECONDS + 1e-6:
        raise ValueError("seconds: čekám %g–%g s" % (MIN_SECONDS, MAX_SECONDS))
    if start + seconds > meta["seconds"] + 0.05:
        raise ValueError("úsek %.1f–%.1f s je za koncem videa (%.1f s)" % (start, start + seconds, meta["seconds"]))
    audio = body.get("audio", True)
    if not isinstance(audio, bool):
        raise ValueError("audio: true nebo false")
    return float(start), float(seconds), audio and meta["audio"]


def is_sha(s):
    return isinstance(s, str) and len(s) == 64 and all(c in "0123456789abcdef" for c in s)


def sweep(now=None, ttl_days=TTL_DAYS, drives=DRIVES, tmp=DRIVE_TMP):
    """Smaže nahraná videa a kostry jobů, které se TTL dní nepoužily (mtime;
    použití videa ho obnoví přes touch). Vrací smazané cesty."""
    now = now or time.time()
    cut = now - ttl_days * 86400
    gone = []
    for d in (drives, tmp):
        for p in glob.glob(os.path.join(d, "*")):
            try:
                if os.path.getmtime(p) < cut:
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
                    gone.append(p)
            except OSError:
                pass
    return gone


# ---------------------------------------------------------------- uložiště videí

def drive_path(sha):
    for ext in (".mp4", ".webm"):
        p = os.path.join(DRIVES, sha + ext)
        if os.path.exists(p):
            return p
    return None


def drive_meta(sha):
    p = os.path.join(DRIVES, sha + ".json")
    if not drive_path(sha) or not os.path.exists(p):
        return None
    with open(p) as fh:
        return json.load(fh)


def touch(sha):
    for p in (drive_path(sha), os.path.join(DRIVES, sha + ".json")):
        if p and os.path.exists(p):
            os.utime(p)


def ffprobe(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise ValueError(415, "soubor není video")
    return json.loads(r.stdout or "{}")


def store(rfile, length, sha):
    """Tělo PUT proudem na disk s průběžným otiskem → metadata. ValueError(kód, text)."""
    if length > MAX_UPLOAD_MB << 20:
        raise ValueError(413, "video má %.0f MB, limit je %d MB — zkrať ho ve Fotkách"
                         % (length / (1 << 20), MAX_UPLOAD_MB))
    os.makedirs(DRIVES, exist_ok=True)
    part = os.path.join(DRIVES, ".%s.%d.part" % (sha, os.getpid() * 1000 + int(time.time() * 1000) % 1000))
    h, left = hashlib.sha256(), length
    try:
        with open(part, "wb") as fh:
            while left:
                chunk = rfile.read(min(left, 1 << 20))
                if not chunk:
                    raise ValueError(400, "tělo skončilo dřív než Content-Length")
                h.update(chunk); fh.write(chunk); left -= len(chunk)
        if h.hexdigest() != sha:
            raise ValueError(409, "otisk nesedí (poslaný %s…, spočítaný %s…)" % (sha[:12], h.hexdigest()[:12]))
        meta = probe_meta(ffprobe(part))
        os.replace(part, os.path.join(DRIVES, sha + meta["ext"]))
        with open(os.path.join(DRIVES, sha + ".json"), "w") as fh:
            json.dump(meta, fh, indent=1)
        return meta
    finally:
        if os.path.exists(part):
            os.remove(part)


# ---------------------------------------------------------------- fáze pose (SPARK)

def run(cmd, timeout=600):
    subprocess.run(cmd, check=True, timeout=timeout)


def pose_graph(tag, clip, src, w, h):
    """Jeden graf: Sapiens2 na klipu i na zdroji, body jako JSON (POSE_KEYPOINT).
    Kreslí se až po výběru osoby a fitu (draw_pose), ne v ComfyUI."""
    def est(img):
        return {"class_type": "Sapiens2Pose",
                "inputs": {"image": img, "sapiens2_model": ["9", 0], "output_format": "openpose",
                           "include_face": False, "frames_per_batch": 4}}
    return {
        "9": {"class_type": "Sapiens2Loader", "inputs": {"checkpoint": "sapiens2_1b_pose.safetensors"}},
        "1": {"class_type": "VHS_LoadVideo",
              "inputs": {"video": clip, "force_rate": FPS, "custom_width": 0, "custom_height": 0,
                         "frame_load_cap": 0, "skip_first_frames": 0, "select_every_nth": 1}},
        "2": est(["1", 0]),
        "4": {"class_type": "SavePoseKpsAsJsonFile", "inputs": {"pose_kps": ["2", 0], "filename_prefix": "drive/%s/f" % tag}},
        "11": {"class_type": "LoadImage", "inputs": {"image": src}},
        "12": {"class_type": "ImageScale",
               "inputs": {"image": ["11", 0], "upscale_method": "lanczos", "width": w, "height": h, "crop": "center"}},
        "13": est(["12", 0]),
        "15": {"class_type": "SavePoseKpsAsJsonFile", "inputs": {"pose_kps": ["13", 0], "filename_prefix": "drive/%s/img" % tag}},
    }


def draw_pose(frames, path, comfy):
    """Body → kostra webm stejným kresličem, na který deleguje Sapiens2DrawPose
    (parametry jako v tools/drive.py draw), vp9 crf 10 @ 16 fps."""
    sys.path.insert(0, comfy)
    from comfy_extras.nodes_sdpose import SDPoseDrawKeypoints
    rgb = None
    for i in range(0, len(frames), 32):                 # po dávkách, ať paměť neroste s délkou
        img = SDPoseDrawKeypoints.execute(frames[i:i + 32], draw_body=True, draw_hands=True, draw_face=False,
                                          draw_feet=True, stick_width=3, face_point_size=3,
                                          score_threshold=KP_MIN).args[0]
        part = (img.clamp(0, 1) * 255).round().byte().cpu().numpy()
        rgb = part if rgb is None else __import__("numpy").concatenate([rgb, part])
    n, h, w, _ = rgb.shape
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "%dx%d" % (w, h),
                    "-r", str(FPS), "-i", "-", "-c:v", "libvpx-vp9", "-crf", "10", "-b:v", "0", "-pix_fmt", "yuv420p",
                    path], input=rgb.tobytes(), check=True, timeout=600)
    return n


def prep(jid):
    """Fáze pose jobu: zapíše drive/tmp/<job>_pose.webm a chains/<job>.json."""
    sys.path.insert(0, HERE)
    import chain
    with open(os.path.join(CHAINS, jid + ".drive.json")) as fh:
        spec = json.load(fh)
    src = os.path.join(chain.IN, spec["source"])
    print("== fáze: pose", flush=True)
    w, h = chain.resolution({"fit": "source"}, src, "draft")
    lens, need = beat_plan(spec["seconds"])
    print("  úsek %.1f–%.1f s → %d beatů %s, kostra %d snímků, render %d×%d"
          % (spec["start"], spec["start"] + spec["seconds"], len(lens), lens, need, w, h), flush=True)

    # klip vepsaný do rozlišení renderu (contain + černé okraje): nic z postavy
    # se neořízne, fit pak kostru napasuje na postavu v obrázku
    clip = "%s_drv.mp4" % jid
    run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % spec["start"], "-i", spec["drive"],
         "-t", "%.3f" % spec["seconds"], "-an",
         "-vf", "fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black"
                % (FPS, w, h, w, h),
         "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "16", os.path.join(chain.IN, clip)])
    out_dir = os.path.join(chain.OUT, jid)
    os.makedirs(out_dir, exist_ok=True)
    audio = None
    if spec.get("audio"):
        audio = os.path.join(out_dir, "drive_audio.m4a")
        try:
            # o vteřinu delší než video: mux pak jen ořízne, nesmyčkuje
            run(["ffmpeg", "-y", "-v", "error", "-ss", "%.3f" % spec["start"], "-i", spec["drive"],
                 "-t", "%.3f" % (spec["seconds"] + 1), "-vn", "-c:a", "aac", "-b:a", "160k", audio], timeout=120)
        except subprocess.CalledProcessError:
            print("  ! zvuk se nepodařilo vyříznout — video bude bez zvuku", flush=True)
            audio = None

    # vlastní složka na každý pokus: stejný graf by ComfyUI vzalo z cache
    # a výstupní node by nic neuložil (opakování po pádu, retry)
    tag = "%s/%d" % (jid, int(time.time()))
    kp_dir = os.path.join(chain.OUT, "drive", tag)
    t0 = time.time()
    chain.submit(pose_graph(tag, clip, spec["source"], w, h), "pose %s" % jid)
    try:
        with open(glob.glob(os.path.join(kp_dir, "f_*.json"))[0]) as fh:
            frames = json.load(fh)
        with open(glob.glob(os.path.join(kp_dir, "img_*.json"))[0]) as fh:
            img_frames = json.load(fh)
    except (IndexError, ValueError):
        die("odhad pózy nevrátil body")
    print("  body: %d snímků za %.0f s" % (len(frames), time.time() - t0), flush=True)

    people = track(frames)
    share = sum(torso(anchors(p)) for p in people) / max(1, len(people))
    print("  trup vidět v %.0f %% snímků" % (100 * share), flush=True)
    if share < MIN_TORSO:
        die("Ve videu není dost dobře vidět postava (trup v %.0f %% snímků, potřeba %.0f %%). "
            "Zkus video s jednou osobou celou v záběru a klidnou kamerou." % (100 * share, 100 * MIN_TORSO))
    img_a = anchors(pick_person(img_frames[0]) if img_frames else None)
    drv_a = median_anchors([a for a in map(anchors, people[:FPS]) if a] or [a for a in map(anchors, people) if a])
    s, tx, ty, mode = fit_transform(img_a, drv_a)
    print("  fit %s: měřítko %.2f, posun %+.0f %+.0f px (obrázek %s)"
          % (mode, s, tx, ty, ",".join(sorted(img_a)) or "bez postavy"), flush=True)

    # kostra: jen hlavní osoba, posunutá fitem; konec doplněný držením
    # posledního snímku, aby žádný beat nechtěl víc snímků, než kostra má
    shift = drift(people)
    out = [{"canvas_width": w, "canvas_height": h,
            "people": [moved(p, s, tx + s * dx, ty + s * dy)] if p else []}
           for p, (dx, dy) in zip(people, shift)]
    out += [out[-1]] * max(0, need - len(out))
    os.makedirs(DRIVE_TMP, exist_ok=True)
    pose = os.path.join(DRIVE_TMP, "%s_pose.webm" % jid)
    n = draw_pose(out, pose, chain.COMFY)
    if n < need:
        die("kostra má %d snímků, beaty chtějí %d" % (n, need))

    user = (spec.get("prompt") or "").strip()
    prompt = DRIVE_PROMPT + (", " + user if user else "")
    m = dict(json.loads(json.dumps(DRIVE_TPL)), name=jid, source=spec["source"], seed=spec["seed"],
             width=w, height=h, _scene="drive", _drive=spec["sha"], _fit=[mode, round(s, 3), round(tx), round(ty)],
             scenes=[{"name": "drive", "beats": [{"control": "tmp/%s" % jid, "prompt": prompt, "length": L}
                                                 for L in lens]}])
    if audio:
        m["audio_file"] = audio
    tmp = os.path.join(CHAINS, jid + ".json.tmp")
    with open(tmp, "w") as fh:
        json.dump(m, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, os.path.join(CHAINS, jid + ".json"))
    shutil.rmtree(os.path.join(chain.OUT, "drive", jid), ignore_errors=True)
    if os.path.exists(os.path.join(chain.IN, clip)):
        os.remove(os.path.join(chain.IN, clip))
    print("  manifest chains/%s.json (%d beatů)" % (jid, len(lens)), flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "prep":
        sys.exit(__doc__)
    prep(sys.argv[2])
