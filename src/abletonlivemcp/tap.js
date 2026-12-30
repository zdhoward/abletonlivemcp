// Max js: read a rolling stereo buffer on the low-priority scheduler.
// Audio passes from plugin~ to plugout~ independently of this observer.
// Streams PCM for synchronized comparisons, or measures here and sends numbers only.
autowatch = 0;
inlets = 1;
outlets = 1;
var ring = new Buffer(jsarguments[1]);
// Per-device stream identity independent of Max's local buffer name expansion.
var instance = Math.floor(Math.random() * 16777215) + 1;
var metricsMode = 0;
var previous = -1;
var sequence = 0;
var lastPoll = 0;
// Frames seen while stopped that can lead into playback, so beat 0 has a preroll.
var history = 0;
var LEAD_MS = 100;
// With the lead, an accepted stall stays inside the ring and loses nothing.
var MARGIN_MS = 400;
// Stream position of the next measured frame. Wraps so it stays exact as a 32-bit float.
var position = 0;
var POSITION_WRAP = 8388608;

function reset() {
    previous = -1;
    sequence = 0;
    history = 0;
    position = 0;
    filled = 0;
}

function metrics_only(value) {
    value = value ? 1 : 0;
    if (value === metricsMode) return;
    metricsMode = value;
    reset();
}

// plugsync~ documents samples per beat, but Live 12.4.17 reports BPM (136.0 at 136 BPM).
// Live's 20-999 BPM range and the matching samples per beat never overlap at audio rates.
function samplesPerBeat(tempo, rate) {
    if (tempo >= 20 && tempo <= 999) return 60 * rate / tempo;
    if (tempo >= 60 * rate / 1000 && tempo <= 60 * rate / 19.9) return tempo;
    return 0;
}

function samples(channel, start, n) {
    var values = ring.peek(channel, start, n);
    return typeof values === "number" ? [values] : values;
}

function list(phase, playing, beat, tempo, flags, dspRate) {
    var frames = ring.framecount();
    var bufferRate = Math.round(1000 * frames / ring.length());
    // record~ writes one frame per DSP sample, whatever rate the buffer was created at.
    var rate = Math.round(dspRate > 0 ? dspRate : bufferRate);
    if (!frames || !rate || !(phase >= 0 && phase <= 1)) return;
    var now = new Date().getTime();
    var end = Math.round(phase * frames) % frames;
    // At 192 kHz a buffer allocated at 44.1 kHz holds only 459 ms of DSP audio.
    var ringMs = 1000 * frames / rate;
    var lead = Math.min(LEAD_MS, ringMs / 4);
    var margin = Math.min(MARGIN_MS, ringMs / 4);
    if (now - lastPoll > ringMs - lead - margin) reset();
    lastPoll = now;
    if (!playing || previous < 0) {
        if (previous >= 0) {
            var seen = history + (end + frames - previous) % frames;
            history = Math.min(seen, Math.floor(rate * lead / 1000));
        }
        previous = end;
        sequence = 0;
        position = 0;
        filled = 0;
        if (!playing) outlet(0, ["/almcp/2/idle", instance, rate, metricsMode]);
        return;
    }
    var spb = samplesPerBeat(tempo, rate);
    var fresh = (end + frames - previous) % frames;
    if (metricsMode) {
        history = 0;
        if (fresh) measure(fresh, frames, rate, [beat, spb, tempo, flags, bufferRate]);
        return;
    }
    if ((flags & 26) !== 26 || !spb) {
        outlet(0, ["/almcp/2/error", instance, rate, tempo, beat, flags]);
        reset();
        return;
    }
    // Real recorded samples only: history never reaches past what this script observed.
    var count = fresh + history;
    previous = (previous + frames - history) % frames;
    history = 0;
    while (count > 0) {
        var n = Math.min(count, 256, frames - previous);
        var l = samples(1, previous, n);
        var r = samples(2, previous, n);
        var message = ["/almcp/2/audio", instance, rate, sequence++, beat - count / spb, spb,
            tempo, flags, bufferRate];
        for (var i = 0; i < n; ++i) message.push(l[i], r[i]);
        outlet(0, message);
        previous = (previous + n) % frames;
        count -= n;
    }
}

// Each recorded frame enters these sums exactly once.
function measure(count, frames, rate, timing) {
    prepare(rate);
    var total = count;
    var peakL = 0, peakR = 0, sumL = 0, sumR = 0, cross = 0;
    var spectrum = {blocks: 0, moment: 0, bands: [0, 0, 0, 0, 0, 0, 0]};
    while (count > 0) {
        var n = Math.min(count, 1024, frames - previous);
        var l = samples(1, previous, n);
        var r = samples(2, previous, n);
        for (var i = 0; i < n; ++i) {
            var a = l[i], b = r[i];
            peakL = Math.max(peakL, Math.abs(a));
            peakR = Math.max(peakR, Math.abs(b));
            sumL += a * a;
            sumR += b * b;
            cross += a * b;
            re[filled] = a * hann[filled];
            im[filled] = b * hann[filled];
            if (++filled === size) {
                analyze(rate, spectrum);
                filled = 0;
            }
        }
        previous = (previous + n) % frames;
        count -= n;
    }
    outlet(0, ["/almcp/2/levels", instance, rate, sequence++].concat(timing,
        [position, total, peakL, peakR, sumL, sumR, cross, spectrum.blocks, spectrum.moment],
        spectrum.bands));
    position = (position + total) % POSITION_WRAP;
}

// Same band edges as audio_analysis.BANDS.
var EDGES = [20, 60, 120, 250, 500, 2000, 6000, 16000];
var size = 0;
var filled = 0;
var hann = [], cosine = [], sine = [], swap = [], re = [], im = [];
var windowPower = 0;

// At least 85 ms per block keeps a few bins inside the lowest band.
function prepare(rate) {
    var wanted = 4096;
    while (wanted < rate * 0.085) wanted *= 2;
    if (wanted === size) return;
    size = wanted;
    filled = 0;
    windowPower = 0;
    for (var i = 0, j = 0; i < size; ++i) {
        var angle = 2 * Math.PI * i / size;
        hann[i] = 0.5 - 0.5 * Math.cos(angle);
        windowPower += hann[i] * hann[i];
        cosine[i] = Math.cos(angle);
        sine[i] = Math.sin(angle);
        swap[i] = j;
        var bit = size >> 1;
        while (j & bit) {
            j ^= bit;
            bit >>= 1;
        }
        j |= bit;
    }
}

// One complex FFT carries both channels: left in the real part, right in the imaginary.
function analyze(rate, spectrum) {
    var i, k, t;
    for (i = 0; i < size; ++i) {
        k = swap[i];
        if (k > i) {
            t = re[i]; re[i] = re[k]; re[k] = t;
            t = im[i]; im[i] = im[k]; im[k] = t;
        }
    }
    for (var half = 1; half < size; half *= 2) {
        var stride = size / (2 * half);
        for (var offset = 0; offset < half; ++offset) {
            var c = cosine[offset * stride], s = sine[offset * stride];
            for (i = offset; i < size; i += 2 * half) {
                k = i + half;
                var x = re[k] * c + im[k] * s;
                var y = im[k] * c - re[k] * s;
                re[k] = re[i] - x;
                im[k] = im[i] - y;
                re[i] += x;
                im[i] += y;
            }
        }
    }
    // One-sided power averaged over both channels, so bands add up to mean square.
    var scale = 1 / (2 * size * windowPower);
    var band = 0;
    for (k = 1; k < size / 2; ++k) {
        var hz = k * rate / size;
        if (hz < EDGES[0]) continue;
        while (band < 7 && hz >= EDGES[band + 1]) ++band;
        if (band === 7) break;
        var m = size - k;
        var power = scale * (re[k] * re[k] + im[k] * im[k] + re[m] * re[m] + im[m] * im[m]);
        spectrum.bands[band] += power;
        spectrum.moment += hz * power;
    }
    ++spectrum.blocks;
}
