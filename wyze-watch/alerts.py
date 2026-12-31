"""Texts you when a bear or any other animal shows up, using Messages on this Mac.

The phone number is in ~/Library/Application Support/Wyze Watch/alerts.json, as {"text_to": "+1..."}.
Remove that file to turn texts off.

    python3 alerts.py --test PHOTO      sends one text and one photo, both marked as a test
"""
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

SETTINGS = Path.home() / "Library" / "Application Support" / "Wyze Watch" / "alerts.json"
PHOTOS = Path.home() / "Pictures" / "Wyze Watch alerts"     # Messages can fail to send files from other folders
QUIET = 600         # seconds before another text, unless it's more likely to be a bear than the last one
ANIMAL, MAYBE, BEAR = 0, 1, 2

ACCOUNT = "(first account whose service type = iMessage)"
CHECK = f'tell application "Messages" to return (connection status of {ACCOUNT}) as text'
WORDS = f'''on run argv
tell application "Messages" to send (item 2 of argv) to participant (item 1 of argv) of {ACCOUNT}
end run'''
PHOTO = f'''on run argv
set pic to POSIX file (item 2 of argv)
tell application "Messages" to send pic to participant (item 1 of argv) of {ACCOUNT}
end run'''
PROGRESS = '''on run argv
tell application "Messages" to return (transfer status of (first file transfer whose name = (item 1 of argv))) as text
end run'''


def messages(script, *args, timeout=30):
    r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        raise RuntimeError(r.stderr.strip()[-160:])
    return r.stdout.strip()


class Alerts:
    def __init__(self, settings=SETTINGS, send=None):
        self.to = json.loads(settings.read_text()).get("text_to", "") if settings.exists() else ""
        self.send, self.problem = send or self.text, ""
        self.last, self.last_level = 0, ANIMAL
        self.jobs = queue.Queue()
        if self.to:
            threading.Thread(target=self.work, daemon=True).start()

    def level(self, t, hit, told):
        """How bear-like this is if it deserves a text now, otherwise None. told is the level already texted this visit."""
        if not self.to or hit["kind"] == "person" or hit.get("doubt"):
            return None
        level = ANIMAL if hit["kind"] != "bear" else MAYBE if hit["name"] == "Possible bear" else BEAR
        if level > told and (t - self.last >= QUIET or level > self.last_level):
            return level

    def tell(self, t, hit, level, photo):
        self.last, self.last_level = t, level
        when = time.strftime("%-I:%M %p", time.localtime(t))
        words = (f"Bear on your camera at {when}. {hit['name']}, {hit['score']:.0%} sure." if level == BEAR
                 else f"Possible bear on your camera at {when}. Check the photo." if level == MAYBE
                 else f"Unknown animal on your camera at {when}. It could be a bear, so check the photo." if hit["name"] == "Animal"
                 else f"{hit['name']} on your camera at {when}.")
        self.jobs.put((words, Path(photo).read_bytes(), hit["box"]))    # read now, since a better look may replace the file

    def work(self):
        if self.send == self.text:
            try:        # also makes macOS ask for permission now, rather than when an animal is outside
                if messages(CHECK, timeout=120) != "connected":
                    self.problem = "Texts may not send, because Messages is offline on this Mac."
            except (RuntimeError, subprocess.TimeoutExpired):
                self.problem = "Texts are blocked. Allow control of Messages in System Settings, Privacy & Security, Automation."
        while True:
            job = self.jobs.get()
            try:
                self.send(*job)
                self.problem = ""
            except Exception as e:
                self.problem = "The last text may not have been sent. Check Messages on this Mac."
                print("text failed:", e, file=sys.stderr, flush=True)
            self.jobs.task_done()

    def text(self, words, photo, box):
        for attempt in range(3):
            try:
                messages(WORDS, self.to, words)
                break
            except RuntimeError:        # Messages said no; a timeout isn't retried, since the text may have gone
                if attempt == 2:
                    raise
                time.sleep(4)
        PHOTOS.mkdir(mode=0o700, exist_ok=True)
        for old in sorted(PHOTOS.glob("*.jpg"))[:-20]:
            old.unlink()
        marked = PHOTOS / f"camera-{time.strftime('%Y%m%d-%H%M%S')}.jpg"
        x, y, w, h = box
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", "pipe:0", "-vf",
                        f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}:color=red:t=4", "-q:v", "3", str(marked)],
                       input=photo, check=True)
        messages(PHOTO, self.to, str(marked))
        for _ in range(15):
            time.sleep(2)
            try:
                state = messages(PROGRESS, marked.name)
            except (RuntimeError, subprocess.TimeoutExpired):
                continue
            if state == "failed":
                raise RuntimeError("the photo was not delivered")
            if state == "finished":
                return "finished"
        return "unknown"


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--test":
        sys.exit(__doc__)
    a = Alerts(send=lambda *_: None)
    if not a.to:
        sys.exit(f"No phone number yet. Add it to {SETTINGS}")
    print("photo transfer:", a.text("TEST from Wyze Watch, not a real bear. Real alerts look like this, followed by a photo.",
                                    Path(sys.argv[2]).read_bytes(), [0.25, 0.65, 0.17, 0.22]))
