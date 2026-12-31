"""Finds and names animals with SpeciesNet, Google's wildlife-camera model. Runs entirely on this Mac.

    python wildlife.py --image a.jpg b.jpg      one JSON line per image
    python wildlife.py --watch FOLDER FFMPEG_INPUT...      watches a stream, saving frames with animals to FOLDER
"""
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HOME = Path.home() / "Library" / "Application Support" / "Wyze Watch"
FOUND = 0.2         # how sure the animal finder must be that something is there
PERSON = 0.5
BEAR = 0.3          # how sure the species model must be, adding up every kind of bear
DOUBT = 0.9         # this sure there's nothing there: listed, but not texted
MAYBE_BEAR = 0.05   # below BEAR but above this is shown as a possible bear
WIDTH, HEIGHT = 1920, 1080
# Things that never move but keep being mistaken for something, as [[x, y, width, height], ...] in 0-1 fractions.
# These depend on where the camera points, so remove the file if you move the camera.
STILL = HOME / "ignore.json"
SAME = 0.8          # how closely a detection must cover one of them to be ignored
SETTLED = 60        # seconds without movement there before it's ignored, in case an animal is in front of it


def overlap(a, b):
    """Shared area of two boxes over their combined area: 1 is identical, 0 is apart."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    both = max(0, w) * max(0, h)
    return both / (a[2] * a[3] + b[2] * b[3] - both)


class Wildlife:
    def __init__(self, folder=HOME / "model"):
        logging.disable(logging.WARNING)
        from speciesnet.classifier import SpeciesNetClassifier
        from speciesnet.detector import SpeciesNetDetector
        self.finder, self.namer = SpeciesNetDetector(str(folder)), SpeciesNetClassifier(str(folder))

    def look(self, img):
        """Returns [{kind, name, score, box}], with box as 0-1 fractions from the top-left."""
        from speciesnet.utils import BBox
        img = img.convert("RGB")
        found = self.finder.predict("frame", self.finder.preprocess(img)).get("detections", [])
        hits, animals = [], []
        for d in found:
            if d["label"] == "human" and d["conf"] >= PERSON:
                hits.append({"kind": "person", "name": "Person", "score": round(d["conf"], 3), "box": d["bbox"], "found": round(d["conf"], 3)})
            elif d["label"] == "animal" and d["conf"] >= FOUND:
                animals.append(d)
        animals = animals[:4]       # sorted with the surest first
        if animals:
            crops = self.namer.preprocess(img, bboxes=[BBox(*d["bbox"]) for d in animals])
            for d, c in zip(animals, self.namer.predict("frame", crops)["classifications_list"]):
                blank = next((s for k, s in zip(c["classes"], c["scores"]) if k.endswith(";blank")), 0)
                if blank > 0.5 and d["conf"] < 0.4:     # both models doubt there's anything there
                    continue
                hit = {**self.name(c["classes"], c["scores"]), "box": d["bbox"], "found": round(d["conf"], 3)}
                if hit["name"] == "Animal":     # not recognized, so all we know is how clearly it was found
                    hit["score"] = hit["found"]
                if hit["kind"] == "animal":     # birds, and spiders on the window, are listed but not texted
                    hit["doubt"] = blank >= DOUBT or self.birdlike(c["classes"], c["scores"])
                hits.append(hit)
        return hits

    @staticmethod
    def birdlike(classes, scores):
        """Whether the guesses lean toward a bird or bug rather than a mammal. The second part of a label is its class."""
        rows = [(c.split(";"), s) for c, s in zip(classes, scores) if not c.endswith(";blank")]
        small = sum(s for c, s in rows if c[1] not in ("", "mammalia"))
        return small > sum(s for _, s in rows) - small

    @staticmethod
    def name(classes, scores):
        """Labels look like 'id;mammalia;carnivora;ursidae;ursus;americanus;american black bear'."""
        rows = [(c.split(";"), s) for c, s in zip(classes, scores)]
        bear = sum(s for c, s in rows if c[3] == "ursidae")
        top, score = rows[0]
        if bear >= MAYBE_BEAR:
            best = next(c for c, _ in rows if c[3] == "ursidae")
            return {"kind": "bear", "name": (best[6].capitalize() if best[4] else "Bear") if bear >= BEAR else "Possible bear",
                    "score": round(bear, 3)}
        pet = {"domestic dog": "dog", "domestic cat": "cat"}.get(top[6])
        if pet and score >= 0.4:
            return {"kind": pet, "name": pet.capitalize(), "score": round(score, 3)}
        known = score >= 0.7 and top[6] not in ("blank", "animal", "human", "vehicle", "no cv result")
        return {"kind": "animal", "name": top[6].capitalize() if known else "Animal", "score": round(score, 3)}


class Frames(threading.Thread):
    """Reads the stream, keeps the newest frame, and notes when something last moved."""

    def __init__(self, source, still=()):
        super().__init__(daemon=True)
        self.still = {tuple(box): 0 for box in still}       # when something last moved at each one
        self.source, self.latest, self.moved, self.back, self.ffmpeg = source, (0, None), 0, None, None

    def run(self):
        import numpy as np
        size = WIDTH * HEIGHT * 3
        while True:
            self.ffmpeg = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *self.source, "-map", "0:v:0", "-vf",
                 f"fps=3,scale={WIDTH}:{HEIGHT}", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
            while len(raw := self.ffmpeg.stdout.read(size)) == size:
                frame, now = np.frombuffer(raw, np.uint8).reshape(HEIGHT, WIDTH, 3), time.time()
                if self.changed(np, frame):
                    self.moved = now
                self.latest = (now, frame)
            self.ffmpeg.wait()
            time.sleep(2)

    def changed(self, np, frame):
        """Compares a 160 x 90 grid of average brightness with a slowly updated background."""
        now = frame[::2, ::2, 1].reshape(90, 6, 160, 6).mean((1, 3))
        if self.back is None:
            self.back = now
            return True
        diff = now - self.back
        diff -= np.median(diff)         # ignore the whole picture getting lighter or darker
        diff[83:, 112:] = 0             # the camera's own clock
        moved = np.abs(diff) > 14
        cells = int(moved.sum())
        for box in self.still:
            x, y, w, h = box
            if moved[int(y * 90):int((y + h) * 90) + 1, int(x * 160):int((x + w) * 160) + 1].sum() >= 6:
                self.still[box] = time.time()
        self.back = now if cells > 8640 else self.back + (now - self.back) * 0.05
        return cells >= 6


    def ignored(self, hit):
        """Whether this is one of the still things rather than an animal. A definite bear is never ignored."""
        if hit["kind"] == "bear" and hit["name"] != "Possible bear":
            return False
        return any(overlap(hit["box"], box) >= SAME and time.time() - at > SETTLED for box, at in self.still.items())


def watch(folder, source):
    from PIL import Image
    frames = Frames(source, json.loads(STILL.read_text()) if STILL.exists() else ())

    def leave(*_):
        if frames.ffmpeg:
            frames.ffmpeg.kill()
        os._exit(0)
    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    frames.start()
    wild = Wildlife()
    wild.look(Image.new("RGB", (WIDTH, HEIGHT)))        # warm up, so the first real frame is quick
    looked = found = told = took = 0
    while True:
        t, frame = frames.latest
        # Look every 0.7 s while an animal is there, every 2 s while something moves, and every 20 s regardless.
        due = t - looked >= (0.7 if t - found < 10 + took else 2 if frames.moved > looked else 20)
        line = {"t": t}
        if due:
            img, looked = Image.fromarray(frame), t
            began = time.time()
            line["hits"] = [h for h in wild.look(img) if not frames.ignored(h)]
            line["took"] = took = round(time.time() - began, 1)
            if line["hits"]:
                found, line["snap"] = t, f"{folder}/{int(t * 1000)}.jpg"
                img.resize((1280, 720)).save(line["snap"], quality=80)
        if due or t - told >= 1:
            told = t
            try:
                print(json.dumps(line), flush=True)
            except BrokenPipeError:                     # Wyze Watch has gone
                leave()
        time.sleep(0.1)


if __name__ == "__main__":
    if sys.argv[1] == "--watch":
        watch(sys.argv[2], sys.argv[3:])
    from PIL import Image
    wild = Wildlife()
    for path in sys.argv[2:]:
        began = time.time()
        found = wild.look(Image.open(path))
        print(json.dumps({"path": path, "hits": found, "ms": round((time.time() - began) * 1000)}), flush=True)
