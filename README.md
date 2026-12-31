# Wyze Watch

Records a Wyze camera on your Mac, spots bears and other animals, and can text you a photo. You can also watch live and play back recordings from your phone at `http://camera.local`.

Everything runs on your Mac. Video isn't uploaded anywhere, except for the photos it texts you if you turn texts on.

## What you need

- A Mac. Apple silicon (M1 or newer) is best. Intel Macs are supported but haven't been tested on a real one. They take longer to check each frame, so they can miss an animal that passes quickly. It won't run on Windows or Linux.
- A Wyze camera on the same network as the Mac. This was built with a Wyze Cam v2. [See which others work](https://github.com/AlexxIT/go2rtc/blob/v1.11.0/internal/wyze/README.md#camera-compatibility).
- The login for the Wyze account the camera is on.
- [Homebrew](https://brew.sh), on Apple silicon only.
- About 11 GB of free space: 2 GB to install, and up to 8 GB of recordings. It also always leaves 5 GB of the disk free.

## 1. Install

Get the code, and stay in this folder for the rest of the steps:

```bash
git clone https://github.com/theopoliss/wyze-watch.git
cd wyze-watch
```

Install the tools it uses. To see which kind of Mac you have, choose **About This Mac** from the Apple menu: Apple silicon says **Chip**, and Intel says **Processor**.

**Apple silicon:**

```bash
brew install ffmpeg uv python@3.13
```

**Intel** (Homebrew no longer has ready-made downloads for these Macs, so this uses [pixi](https://pixi.sh)):

```bash
curl -fsSL https://pixi.sh/install.sh | sh
export PATH="$HOME/.pixi/bin:$PATH"
pixi global install ffmpeg uv python=3.13
```

The rest is the same on both.

Install [go2rtc](https://github.com/AlexxIT/go2rtc), which connects to the camera:

```bash
mkdir -m 700 ~/go2rtc
CHIP=$([ "$(uname -m)" = arm64 ] && echo arm64 || echo amd64)
curl -fL https://github.com/AlexxIT/go2rtc/releases/download/v1.11.0/go2rtc_darwin_$CHIP.tar.gz | tar -xz -C ~/go2rtc
```

Install [SpeciesNet](https://github.com/google/cameratrapai), Google's wildlife model, which finds and names the animals. This downloads about 500 MB of model files, plus the packages that run them:

```bash
W="$HOME/Library/Application Support/Wyze Watch"
mkdir -p "$W/model"
uv venv --python 3.12 "$W/env"
uv pip install --python "$W/env/bin/python" speciesnet==5.0.6
curl -fL https://www.kaggle.com/api/v1/models/google/speciesnet/pyTorch/v4.0.3a/1/download | tar -xz -C "$W/model"
curl -fL -o "$W/model/md_v5a.0.1.pt" https://github.com/agentmorris/MegaDetector/releases/download/v5.0/md_v5a.0.1.pt
sed -i '' 's#https://.*/md_v5a#md_v5a#' "$W/model/info.json"
```

## 2. Connect your camera

Create go2rtc's settings file. These settings let only this Mac reach go2rtc, which matters because the file will hold your Wyze login:

```bash
cat > ~/go2rtc/go2rtc.yaml <<'END'
app:
  modules: [api, ws, rtsp, webrtc, mp4, hls, mjpeg, wyze]
api:
  listen: "127.0.0.1:1984"
rtsp:
  listen: "127.0.0.1:8554"
webrtc:
  listen: "127.0.0.1:8555"
  ice_servers: []
END
chmod 600 ~/go2rtc/go2rtc.yaml
```

Start it:

```bash
~/go2rtc/go2rtc_darwin_* -config ~/go2rtc/go2rtc.yaml
```

Then:

1. Open <http://127.0.0.1:1984/add.html> and click **Wyze**.
2. Click **Get your API Key** and follow Wyze's steps. You'll get an API ID and an API key.
3. Fill in the API ID, API key, and your Wyze email and password, then click **login**. Your cameras appear in a list.
4. Copy your camera's `wyze://` address from the list.
5. Open `~/go2rtc/go2rtc.yaml` in a text editor and add these lines at the end, with your address in place of the example. Keep the name `wyze_cam`.

   ```yaml
   streams:
     wyze_cam:
       - wyze://PASTE-YOUR-ADDRESS-HERE
   ```

6. Go back to Terminal and press Control-C to stop go2rtc. Wyze Watch starts it for you from now on.

**If the login fails:**

- `unexpected end of JSON input` usually means too many tries. Wait 10 minutes, then try once.
- If you sign in to Wyze with Google or Apple, you need a Wyze password too. Use **Forgot password** on Wyze's site to set one.

## 3. Start recording

```bash
python3.13 wyze-watch/watch.py
```

Open <http://127.0.0.1:8090> to watch live, play back recordings and see sightings. Detection can take a couple of minutes to start the first time.

It records only while this is running and the Mac is awake. Press Control-C to stop.

## 4. Watch from your phone

First choose a password. It needs at least 8 letters or numbers. Capitals, spaces and hyphens don't count.

```bash
nano wyze-viewer/password.txt
```

Type the password, then press Control-O, Return and Control-X. If you skip this, a random password is created and saved in that file.

Leave Wyze Watch running, open a second Terminal window in this folder, and run:

```bash
python3.13 wyze-viewer/viewer.py
```

If macOS asks whether to accept incoming connections, choose **Allow**. Then open `http://camera.local` on any device on the same wifi and sign in.

- **To change the password,** edit `password.txt`. This also signs every device out.
- **If `camera.local` doesn't open,** use the Mac's address instead. Run `ipconfig getifaddr en0` and open `http://` followed by that number.
- **Run it on one Mac per network,** because two would both claim the name `camera.local`.
- **Stop it when the Mac is on someone else's wifi.** Anyone on the same network can open the sign-in page, and the connection isn't encrypted.

## 5. Get texts (optional)

Texts are sent as iMessages from the Apple Account signed in to Messages on this Mac, so the phone receiving them needs iMessage. Put its number here, starting with the country code:

```bash
echo '{"text_to": "+15555550123"}' > "$HOME/Library/Application Support/Wyze Watch/alerts.json"
```

Send yourself a test with any photo:

```bash
python3.13 wyze-watch/alerts.py --test ~/Pictures/some-photo.jpg
```

If macOS asks to let Terminal control Messages, choose **Allow**. Then restart Wyze Watch.

You'll get a text for any animal except birds and bugs, at most one every 10 minutes unless the next one looks more like a bear. People are listed on the page but not texted. To turn texts off, delete `alerts.json` and restart Wyze Watch.

**Don't rely on this for safety.** It can miss a bear, especially one that's small in the picture, and it hasn't been tested on a real bear or in the dark.

## Where things are kept

| What | Where |
|---|---|
| Recordings and sightings | `~/Movies/Wyze Watch` |
| Photos it texted | `~/Pictures/Wyze Watch alerts` (the last 20 or so) |
| Wyze login | `~/go2rtc/go2rtc.yaml` |
| Phone number and wildlife model | `~/Library/Application Support/Wyze Watch` |
| Password for `camera.local` | `wyze-viewer/password.txt` |

When recordings reach 8 GB, the oldest footage with nothing in it is deleted first. To change the limit, start it with `--limit-gb 20`, for example.
