"""The streamer's cam is looked for in each clip's own stretch, not once for the whole video.

A webcam that sits in the top-left for one clip and moves to the bottom-right for the next gets its own box
on each clip. A sure local find does not spend an AI call; the AI is asked only when the local find is not
sure. A box from before is only used as a fallback when it still sits on a camera in this clip's frames."""
import os
import shutil
import subprocess
import sys
import tempfile

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-fc-clips-")
os.environ["PEAKCUT_AI_KEY"] = ""
os.environ["PEAKCUT_AI_KEY_FILE"] = ""
os.environ["PEAKCUT_AI_MODELS"] = ""
sys.path.insert(0, ".")
from studio import facecam, jobs  # noqa: E402

fails = []


def check(name, ok, detail=None):
    ok = bool(ok)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {detail!r}"))
    if not ok:
        fails.append(name)


work = tempfile.mkdtemp(prefix="pc-fc-clips-work-")
NOISE = "nullsrc=s=1280x720:r=25,noise=alls=24:allf=t"
try:
    def make(name, where):
        path = os.path.join(work, name)
        subprocess.run(["ffmpeg", "-y", "-v", "error",
                        "-f", "lavfi", "-i", NOISE,
                        "-f", "lavfi", "-i", "color=c=0xC08050:size=300x170:rate=25",
                        "-filter_complex", f"[0:v][1:v]overlay={where}[v]", "-map", "[v]",
                        "-frames:v", "100", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", path], check=True)
        return path

    first = make("first.mp4", "0:0")
    second = make("second.mp4", "980:550")
    both = os.path.join(work, "both.mp4")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", first, "-i", second,
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", both], check=True)

    # ---- the same file, looked at over one clip's stretch or the other
    a = facecam.detect(both, window=(0.5, 3.5)) or {}
    b = facecam.detect(both, window=(4.3, 7.7)) or {}
    check("the first clip finds the webcam top-left", a.get("corner") == "top-left" and abs(a.get("x", 0)) <= 3, a)
    check("the second clip finds the webcam bottom-right", b.get("corner") == "bottom-right" and b.get("x", 0) > 900, b)
    check("the two clips find different boxes", (a.get("x"), a.get("y")) != (b.get("x"), b.get("y")), (a, b))
    check("a window past the end finds no webcam", facecam.detect(first, window=(9, 10)) is None)
    check("an empty window finds no webcam", facecam.detect(first, window=(3, 3)) is None)
    check("...while the same file without a window still has one", facecam.detect(first) is not None)

    old_first = {"x": 0.0, "y": 0.0, "w": 300 / 1280, "h": 170 / 720}
    old_second = {"x": 980 / 1280, "y": 550 / 720, "w": 300 / 1280, "h": 170 / 720}
    check("an old box that still fits the clip is accepted", facecam.check_box(both, old_second, window=(4.3, 7.7)) is not None)
    check("an old box from another position is not used", facecam.check_box(both, old_first, window=(4.3, 7.7)) is None)

    # ---- local first: a sure local answer never spends an AI call
    asked = []

    def ask(jpeg):
        asked.append(jpeg)
        return {"looked": True, "box": None}

    got = facecam.detect_clip(both, ask=ask, window=(0.5, 3.5))
    check("a sure local find skips the AI", got and got.get("conf") == "high" and not asked, (got, len(asked)))

    # ---- the streamer-cam finder: local first, AI only when the local finder is not sure
    orig_local, orig_ai = facecam.find_local, facecam.find_ai
    local_box = {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}
    ai_box = {"x": 0.6, "y": 0.6, "w": 0.2, "h": 0.2}
    try:
        calls = []
        facecam.find_local = lambda *a, **k: (local_box, True)
        facecam.find_ai = lambda *a, **k: (calls.append(1) or ai_box, True)
        check("a sure local box is kept without AI", facecam.find([both], local_first=True) == local_box and not calls, calls)

        calls = []
        facecam.find_local = lambda *a, **k: (local_box, False)
        facecam.find_ai = lambda *a, **k: (calls.append(1) or ai_box, True)
        check("an unsure local box asks the AI", facecam.find([both], local_first=True) == ai_box and len(calls) == 1, calls)

        facecam.find_local = lambda *a, **k: (local_box, False)
        facecam.find_ai = lambda *a, **k: (None, False)
        check("without a usable AI the local box is still used", facecam.find([both], local_first=True) == local_box)

        facecam.find_local = lambda *a, **k: (None, False)
        facecam.find_ai = lambda *a, **k: (None, True)
        check("the AI saying there is no cam is taken", facecam.find([both], local_first=True) is None)
    finally:
        facecam.find_local, facecam.find_ai = orig_local, orig_ai

    # ---- gameplay: each clip gets its own box and cache
    orig_detect, orig_check = facecam.detect_clip, facecam.check_box
    try:
        seen = []

        def fake_detect(src, ask=None, window=None):
            seen.append((ask, tuple(round(v, 2) for v in window)))
            if window[0] < 4:
                return {"x": 0, "y": 0, "w": 299, "h": 169, "conf": "high"}
            return {"x": 978, "y": 548, "w": 301, "h": 171, "conf": "high"}

        facecam.detect_clip = fake_detect
        job = {"width": 1280, "height": 720}
        c1 = {"start": 8.5, "end": 11.5, "status": "rendering"}
        c2 = {"start": 12.5, "end": 15.5, "status": "rendering"}
        b1 = jobs._clip_facecam(job, c1, both, (0.5, 3.5))
        b2 = jobs._clip_facecam(job, c2, both, (4.5, 7.5))
        check("the first clip keeps its own gameplay box", b1 == [0, 0, 299, 169] and c1["facecam"] == b1, (b1, c1))
        check("the second clip gets its own, not the first clip's", b2 == [978, 548, 301, 171] and c2["facecam"] == b2, (b2, c2))
        check("the two clips were looked at separately", len(seen) == 2 and seen[0][1] != seen[1][1], seen)
        check("a fetched video may fall back to the AI", seen[0][0] is not None, seen[0])
        again = jobs._clip_facecam(job, c1, both, (0.5, 3.5))
        check("an unchanged clip reuses its cached box", again == b1 and len(seen) == 2, (again, seen))
        live = {"kind": "live", "width": 1280, "height": 720}
        cl = {"start": 24.5, "end": 27.5}
        bl = jobs._clip_facecam(live, cl, both, (0.5, 3.5))
        check("a live clip looks at its own footage without waiting on the AI", bl == [0, 0, 299, 169] and seen[-1][0] is None, (bl, seen[-1]))
        public = jobs.public({"source": {}, "clips": [c1]})["clips"][0]
        check("the cached cam key is not sent to the browser", "cam_found" not in public, public)

        # fallback: the last box is only used when it still holds on this clip's frames
        seen_check = []
        facecam.detect_clip = lambda *a, **k: None
        facecam.check_box = lambda src, box, window=None: (seen_check.append(box) or None)
        c3 = {"start": 16.5, "end": 19.5}
        b3 = jobs._clip_facecam(job, c3, both, (4.5, 7.5))
        check("an old box that no longer fits is dropped", b3 is None and c3.get("facecam") is None, (b3, c3))
        check("the fallback is tested against the new clip's frames", bool(seen_check) and len(seen_check) == 1, seen_check)

        facecam.check_box = lambda src, box, window=None: {"x": 0.5, "y": 0.25, "w": 0.25, "h": 0.25}
        c4 = {"start": 20.5, "end": 23.5}
        b4 = jobs._clip_facecam(job, c4, both, (4.5, 7.5))
        check("an old box that still fits is used as fallback", b4 == [640, 180, 320, 180] and c4["facecam"] == b4, (b4, c4))

        # ---- style with the streamer's cam: manual boxes win; auto boxes are per clip
        orig_find = facecam.find
        try:
            find_seen = []

            def fake_find(paths, n=10, window=None, local_first=False, ai=True):
                find_seen.append((window, local_first, ai))
                if window and window[0] > 4:
                    return {"x": 0.7, "y": 0.7, "w": 0.2, "h": 0.2}
                return {"x": 0.05, "y": 0.05, "w": 0.2, "h": 0.2}

            facecam.find = fake_find
            job2 = {}
            manual_style = {"x": 0.3, "y": 0.3, "w": 0.2, "h": 0.2}
            cm = {"look": {"cam": {"x": 0.1}, "cam_src": manual_style}}
            check("a box drawn on the style always wins", jobs._clip_cam(job2, cm, None, both, (0.5, 3.5)) == manual_style and not find_seen, find_seen)

            manual_who = {"cam": manual_style, "cam_auto": False}
            cw = {"look": {"cam": {"x": 0.1}}}
            check("a cam set by hand on the streamer always wins", jobs._clip_cam(job2, cw, manual_who, both, (0.5, 3.5)) == manual_style and not find_seen, find_seen)

            auto_who = {"cam": {"x": 0.4, "y": 0.4, "w": 0.2, "h": 0.2}, "cam_auto": True}
            c5 = {"look": {"cam": {"x": 0.1}}}
            c6 = {"look": {"cam": {"x": 0.1}}}
            v1 = jobs._clip_cam(job2, c5, auto_who, both, (0.5, 3.5))
            v2 = jobs._clip_cam(job2, c6, auto_who, both, (4.5, 7.5))
            check("auto cam is found by itself for the first clip", v1 == {"x": 0.05, "y": 0.05, "w": 0.2, "h": 0.2}, v1)
            check("the next clip is looked at again and gets its own box", v2 == {"x": 0.7, "y": 0.7, "w": 0.2, "h": 0.2}, v2)
            check("the style's find was asked local-first for each clip", len(find_seen) == 2 and all(x[1] for x in find_seen), find_seen)
            v1b = jobs._clip_cam(job2, c5, auto_who, both, (0.5, 3.5))
            check("an unchanged style clip reuses its cached box", v1b == v1 and len(find_seen) == 2, (v1b, find_seen))
            c7 = {"look": {"cam": {"x": 0.1}}}
            jobs._clip_cam({"kind": "live"}, c7, auto_who, both, (0.5, 3.5))
            check("a live style clip looks locally without the AI", find_seen[-1][1] and find_seen[-1][2] is False, find_seen[-1])
        finally:
            facecam.find = orig_find
    finally:
        facecam.detect_clip, facecam.check_box = orig_detect, orig_check
finally:
    shutil.rmtree(work, ignore_errors=True)

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
