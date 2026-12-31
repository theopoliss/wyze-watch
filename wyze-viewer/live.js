import {VideoRTC} from '/video-rtc.js';

if (self !== top) document.documentElement.classList.add('inside');     // shown within the playback page

const $ = id => document.getElementById(id);
const stage = $('stage'), note = $('note'), state = $('state'), sound = $('sound'), full = $('full');

customElements.define('live-video', class extends VideoRTC {
    oninit() {
        super.oninit();
        this.video.controls = false;
    }
});

let video;
if ('MediaSource' in window || 'ManagedMediaSource' in window) {
    const player = document.createElement('live-video');
    player.mode = 'mse';
    stage.prepend(player);
    player.src = '/api/ws';
    video = player.video;
} else {
    // iPhones before iOS 17.1 can only play the slower HLS version.
    video = document.createElement('video');
    Object.assign(video, {src: '/api/stream.m3u8', autoplay: true, muted: true, playsInline: true});
    stage.prepend(video);
}

const showSound = () => { sound.textContent = video.muted ? 'Unmute' : 'Mute'; };
video.addEventListener('volumechange', showSound);
sound.onclick = () => { video.muted = !video.muted; video.play().catch(() => {}); };
showSound();

if (stage.requestFullscreen) {
    full.onclick = () => document.fullscreenElement ? document.exitFullscreen() : stage.requestFullscreen();
} else if (video.webkitEnterFullscreen) {
    full.onclick = () => video.webkitEnterFullscreen();
} else {
    full.hidden = true;
}
stage.onclick = () => { if (video.paused) video.play().catch(() => {}); };

// "Live" means the picture is actually moving, not just that a connection is open.
let last = 0, stuckSince = Date.now();
setInterval(async () => {
    if (document.hidden) { stuckSince = Date.now(); return; }
    const moving = video.currentTime !== last;
    last = video.currentTime;
    if (moving) stuckSince = Date.now();
    const stuck = Date.now() - stuckSince;
    if (stuck < 3000 && last > 0) {
        state.textContent = 'Live'; state.className = 'live'; note.hidden = true;
        return;
    }
    state.className = ''; note.hidden = false;
    if (video.paused && video.readyState > 2) {
        state.textContent = 'Not live'; note.textContent = 'Tap the picture to start';
        return;
    }
    state.textContent = 'Not live';
    note.textContent = stuck > 12000
        ? 'No picture yet. Check that the camera has power and go2rtc is running on the Mac.'
        : 'Connecting to the camera…';
    if (stuck > 5000) {
        const r = await fetch('/live.js', {cache: 'no-store'}).catch(() => null);
        if (!r) note.textContent = 'Can’t reach the Mac. Check that it’s awake and on the same wifi.';
        else if (r.status === 401) location.reload();
    }
}, 1000);
