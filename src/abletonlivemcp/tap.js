// Max js: read a rolling stereo buffer on the low-priority scheduler.
// Audio passes from plugin~ to plugout~ independently of this observer.
autowatch = 0;
inlets = 1;
outlets = 1;
var ring = new Buffer(jsarguments[1]);
// Per-device stream identity independent of Max's local buffer name expansion.
var instance = Math.floor(Math.random() * 16777215) + 1;
var previous = -1;
var sequence = 0;
var lastPoll = 0;
// Frames seen while stopped that can lead into playback, so beat 0 has a preroll.
var history = 0;
var LEAD_MS = 100;
// With the lead this stays inside the 2000 ms ring, so a stalled poll loses nothing.
var STALL_MS = 1500;

function reset() {
    previous = -1;
    sequence = 0;
    history = 0;
}

function list(phase, playing, beat, spb, flags) {
    var frames = ring.framecount();
    var rate = Math.round(1000 * frames / ring.length());
    if (!frames || !rate || !(phase >= 0 && phase <= 1)) return;
    var now = new Date().getTime();
    var end = Math.round(phase * frames) % frames;
    if (now - lastPoll > STALL_MS) reset();
    lastPoll = now;
    if (!playing || previous < 0) {
        if (previous >= 0) {
            var seen = history + (end + frames - previous) % frames;
            history = Math.min(seen, Math.round(rate * LEAD_MS / 1000));
        }
        previous = end;
        sequence = 0;
        if (!playing) outlet(0, ["/almcp/idle", instance, rate]);
        return;
    }
    if ((flags & 26) !== 26 || !(spb > 0)) {
        outlet(0, ["/almcp/error", instance]);
        reset();
        return;
    }
    // Real recorded samples only: history never reaches past what this script observed.
    var count = (end + frames - previous) % frames + history;
    previous = (previous + frames - history) % frames;
    history = 0;
    while (count > 0) {
        var n = Math.min(count, 256, frames - previous);
        var l = ring.peek(1, previous, n);
        var r = ring.peek(2, previous, n);
        var message = ["/almcp/audio", instance, rate, sequence++, beat - count / spb, spb];
        if (n === 1) {
            message.push(typeof l === "number" ? l : l[0], typeof r === "number" ? r : r[0]);
        } else {
            for (var i = 0; i < n; ++i) message.push(l[i], r[i]);
        }
        outlet(0, message);
        previous = (previous + n) % frames;
        count -= n;
    }
}
