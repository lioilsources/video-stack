"""Testy "Podle videa" bez GPU a bez ComfyUI: python -m unittest discover -s tests"""
import hashlib, io, json, os, shutil, subprocess, sys, tempfile, time, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import drive_job as dj  # noqa: E402


def probe(fmt="mov,mp4,m4a,3gp,3g2,mj2", dur="8.5", w=1080, h=1920, audio=True, rot=None, video=True):
    streams = []
    if video:
        v = {"codec_type": "video", "width": w, "height": h, "avg_frame_rate": "30000/1001"}
        if rot is not None:
            v["side_data_list"] = [{"rotation": rot}]
        streams.append(v)
    if audio:
        streams.append({"codec_type": "audio"})
    return {"streams": streams, "format": {"format_name": fmt, "duration": dur}}


class BeatPlan(unittest.TestCase):
    def check(self, seconds):
        lens, have = dj.beat_plan(seconds)
        need = dj.frames_for(seconds)
        for L in lens:
            self.assertEqual((L - 1) % 4, 0, lens)
            self.assertLessEqual(L, dj.BEAT_MAX)
            self.assertGreaterEqual(L, dj.MIN_LAST)
        self.assertEqual(have, lens[0] + sum(L - dj.CROSSFADE for L in lens[1:]))
        self.assertGreaterEqual(have, need)
        self.assertLess(have - need, 4 + dj.MIN_LAST)          # nepřestřelí o celý beat
        return lens

    def test_ranges(self):
        for s in (2, 2.3, 3.7, 5, 5.06, 5.2, 7.5, 8, 9.99, 10):
            self.check(s)

    def test_examples(self):
        self.assertEqual(self.check(2), [33])
        self.assertEqual(self.check(5), [81])
        self.assertEqual(len(self.check(8)), 2)
        self.assertEqual(len(self.check(10)), 3)

    def test_estimate_grows(self):
        self.assertLess(dj.minutes_est(1), dj.minutes_est(3))


def person(pts, conf=0.9, extra=None):
    """Osoba ve formátu POSE_KEYPOINT: 18 bodů OpenPose, chybějící s jistotou 0."""
    k = [0.0] * 54
    idx = dict(dj.KP, nose=0, rknee=9, lknee=12)
    for name, (x, y) in pts.items():
        i = idx[name]
        k[3 * i:3 * i + 3] = [x, y, conf]
    p = {"pose_keypoints_2d": k, "hand_left_keypoints_2d": [0.0] * 63}
    p.update(extra or {})
    return p


BODY = {"nose": (240, 150), "neck": (240, 200), "rsho": (200, 210), "lsho": (280, 210),
        "rhip": (220, 420), "lhip": (260, 420), "rknee": (220, 600), "lknee": (260, 600)}


def shifted(pts, dx, dy, s=1.0):
    return {k: (x * s + dx, y * s + dy) for k, (x, y) in pts.items()}


class Anchors(unittest.TestCase):
    def test_reads_points(self):
        a = dj.anchors(person(BODY))
        self.assertEqual(a["neck"], (240, 200))
        self.assertEqual(set(a), set(dj.KP))
        self.assertTrue(dj.torso(a))

    def test_low_confidence_is_missing(self):
        a = dj.anchors(person(BODY, conf=0.1))
        self.assertEqual(a, {})
        self.assertFalse(dj.torso(a))
        self.assertEqual(dj.anchors(None), {})

    def test_waist_up_still_torso(self):
        self.assertTrue(dj.torso(dj.anchors(person({k: BODY[k] for k in ("neck", "lsho")}))))

    def test_median(self):
        m = dj.median_anchors([{"neck": (10, 10)}, {"neck": (12, 30)}, {"neck": (100, 20)}, {}])
        self.assertEqual(m["neck"], (12, 20))


class People(unittest.TestCase):
    W, H = 480, 832

    def frame(self, *people):
        return {"canvas_width": self.W, "canvas_height": self.H, "people": list(people)}

    def test_biggest_central_wins(self):
        small = person(shifted(BODY, -200, 0, 0.4))
        big = person(BODY)
        self.assertIs(dj.pick_person(self.frame(small, big)), big)
        self.assertIsNone(dj.pick_person(self.frame()))

    def test_track_sticks_to_the_same_person(self):
        main = person(BODY)
        other = person(shifted(BODY, 180, 0, 1.05))         # o kousek větší, ale jinde
        frames = [self.frame(main), self.frame(other, person(shifted(BODY, 4, 0)))]
        out = dj.track(frames)
        self.assertEqual(dj.anchors(out[1])["neck"], (244, 200))

    def test_drift_removes_walking_keeps_dance(self):
        import math as m
        people = []
        for i in range(64):
            walk = 3.0 * i                                   # pomalu doprava
            dance = 20 * m.sin(i * 2.5)                      # rychlé kmitání
            people.append(person(shifted(BODY, walk + dance, 0)))
        out = [dj.anchors(dj.moved(p, 1, dx, dy))["neck"][0]
               for p, (dx, dy) in zip(people, dj.drift(people))]
        mid = out[8:56]
        self.assertLess(abs(sum(mid) / len(mid) - out[8]), 25)      # chůze pryč
        self.assertGreater(max(mid) - min(mid), 25)                 # tanec zůstal
        self.assertEqual(dj.drift([None, None]), [(0.0, 0.0)] * 2)

    def test_moved(self):
        p = dj.moved(person(BODY), 2.0, 10, -5)
        self.assertEqual(dj.anchors(p)["neck"], (490, 395))
        self.assertEqual(p["hand_left_keypoints_2d"], [0.0] * 63)   # nevidět body zůstanou nulové


class Fit(unittest.TestCase):
    img = {"neck": (240, 200), "lsho": (280, 205), "rsho": (200, 205), "lhip": (260, 440), "rhip": (220, 440)}

    def test_torso_scales_and_aligns_hips(self):
        drv = {"neck": (100, 100), "lhip": (110, 220), "rhip": (90, 220)}
        s, tx, ty, mode = dj.fit_transform(self.img, drv)
        self.assertEqual(mode, "torso")
        self.assertAlmostEqual(s, 2.0, places=3)
        self.assertAlmostEqual(s * 100 + tx, 240, places=3)      # střed boků sedí
        self.assertAlmostEqual(s * 220 + ty, 440, places=3)

    def test_waist_up_uses_shoulders(self):
        img = {k: v for k, v in self.img.items() if "hip" not in k}
        drv = {"neck": (100, 100), "lsho": (120, 102), "rsho": (80, 102), "lhip": (110, 220), "rhip": (90, 220)}
        s, tx, ty, mode = dj.fit_transform(img, drv)
        self.assertEqual(mode, "shoulders")
        self.assertAlmostEqual(s, 2.0, places=2)
        self.assertAlmostEqual(s * 100 + tx, 240, places=3)
        self.assertAlmostEqual(s * 100 + ty, 200, places=3)

    def test_clamped_and_fallback(self):
        s, *_ = dj.fit_transform(self.img, {"neck": (100, 100), "lhip": (100, 110), "rhip": (100, 110)})
        self.assertEqual(s, 3.0)
        self.assertEqual(dj.fit_transform({}, {"neck": (1, 1)})[3], "none")


class Meta(unittest.TestCase):
    def test_phone_video(self):
        m = dj.probe_meta(probe(w=1920, h=1080, rot=-90))
        self.assertEqual((m["width"], m["height"]), (1080, 1920))    # rotace z metadat
        self.assertEqual(m["ext"], ".mp4")
        self.assertTrue(m["audio"])
        self.assertAlmostEqual(m["fps"], 29.97, places=2)

    def test_webm_without_audio(self):
        m = dj.probe_meta(probe(fmt="matroska,webm", audio=False))
        self.assertEqual(m["ext"], ".webm")
        self.assertFalse(m["audio"])

    def test_rejects(self):
        for p, code in ((probe(video=False), 415), (probe(fmt="gif"), 415), (probe(dur="1.2"), 422),
                        (probe(dur="300"), 422)):
            with self.assertRaises(ValueError) as e:
                dj.probe_meta(p)
            self.assertEqual(e.exception.args[0], code, p)


class Job(unittest.TestCase):
    meta = {"seconds": 30.0, "audio": True}

    def test_defaults(self):
        self.assertEqual(dj.check_job({}, self.meta), (0.0, dj.MAX_SECONDS, True))
        self.assertEqual(dj.check_job({"start": 25}, self.meta), (25.0, 5.0, True))
        self.assertEqual(dj.check_job({"audio": True}, {"seconds": 5, "audio": False})[2], False)

    def test_errors(self):
        for body in ({"start": -1}, {"start": 29.5}, {"seconds": 1}, {"seconds": 11}, {"start": 25, "seconds": 8},
                     {"audio": "ano"}, {"start": "0"}):
            with self.assertRaises(ValueError, msg=body):
                dj.check_job(body, self.meta)

    def test_sha(self):
        self.assertTrue(dj.is_sha("a" * 64))
        for s in ("A" * 64, "a" * 63, "../" + "a" * 61, None, 5):
            self.assertFalse(dj.is_sha(s))


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old = dj.DRIVES
        dj.DRIVES = os.path.join(self.dir, "drives")

    def tearDown(self):
        dj.DRIVES = self.old
        shutil.rmtree(self.dir)

    def test_wrong_sha_leaves_nothing(self):
        data = b"x" * 1000
        with self.assertRaises(ValueError) as e:
            dj.store(io.BytesIO(data), len(data), "0" * 64)
        self.assertEqual(e.exception.args[0], 409)
        self.assertEqual(os.listdir(dj.DRIVES), [])

    def test_too_big(self):
        with self.assertRaises(ValueError) as e:
            dj.store(io.BytesIO(b""), (dj.MAX_UPLOAD_MB << 20) + 1, "0" * 64)
        self.assertEqual(e.exception.args[0], 413)

    def test_not_a_video(self):
        data = b"not a video at all" * 100
        with self.assertRaises(ValueError) as e:
            dj.store(io.BytesIO(data), len(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(e.exception.args[0], 415)

    @unittest.skipUnless(shutil.which("ffmpeg"), "bez ffmpeg")
    def test_real_video(self):
        src = os.path.join(self.dir, "a.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=64x112:r=30:d=3",
                        "-f", "lavfi", "-i", "sine=d=3", "-shortest", "-pix_fmt", "yuv420p", src], check=True)
        with open(src, "rb") as fh:
            data = fh.read()
        sha = hashlib.sha256(data).hexdigest()
        meta = dj.store(io.BytesIO(data), len(data), sha)
        self.assertEqual((meta["width"], meta["height"], meta["audio"]), (64, 112, True))
        self.assertAlmostEqual(meta["seconds"], 3, delta=0.1)
        self.assertEqual(dj.drive_meta(sha)["ext"], ".mp4")
        self.assertTrue(dj.drive_path(sha).endswith(sha + ".mp4"))


class Sweep(unittest.TestCase):
    def test_ttl(self):
        d = tempfile.mkdtemp()
        try:
            drives, tmp = os.path.join(d, "drives"), os.path.join(d, "tmp")
            os.makedirs(drives); os.makedirs(tmp)
            old, new = os.path.join(drives, "a.mp4"), os.path.join(drives, "b.mp4")
            stale = os.path.join(tmp, "j_pose.webm")
            for p in (old, new, stale):
                open(p, "w").close()
            now = time.time()
            for p in (old, stale):
                os.utime(p, (now - 8 * 86400, now - 8 * 86400))
            gone = dj.sweep(now=now, drives=drives, tmp=tmp)
            self.assertEqual(sorted(gone), sorted([old, stale]))
            self.assertTrue(os.path.exists(new))
        finally:
            shutil.rmtree(d)


class Catalog(unittest.TestCase):
    def test_limits(self):
        l = dj.limits()
        self.assertLessEqual(l["min_seconds"], l["max_seconds"])
        self.assertLess(l["max_upload_mb"], 100)
        self.assertTrue(json.dumps(l))


if __name__ == "__main__":
    unittest.main()
