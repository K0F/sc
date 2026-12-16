// 2026_grid_chime.scd — 50 Hz harmonic grid chime (core-UGen WASM-safe, auto-compiled via boxC hook)
// --techne & kof
(
p = ProxySpace.push(s);
p.makeTempoClock;
p.clock.tempo = 120/60;
)

(
~gridchime.ar(2);
~gridchime.quant = 4;
~gridchime.fadeTime = 2;
~gridchime = {
    var tempo = ~tempo.kr;
    var trig = Impulse.kr(tempo / [1, 2, 3, 4]);
    var env = Decay2.kr(trig, 0.015, [0.45, 0.9, 1.4, 2.2]);
    var base = 50.0 * [2, 3, 5, 7] * (1 + (SinOsc.kr(tempo / 32) * 0.002));
    var mod = SinOsc.ar(base * [1.5, 2.0, 2.5, 3.0]) * base * 0.35 * env;
    var sig = SinOsc.ar(base + mod, 0, env * 0.25);
    sig = RLPF.ar(sig, base * 3 + (LFTri.kr(tempo / 16).range(150, 1400)), 0.35);
    sig = sig + (CombN.ar(sig, 0.6, [0.25, 0.375, 0.5, 0.1875], 2.4) * 0.32);
    sig = LeakDC.ar(Splay.ar(sig, 0.65));
    Limiter.ar(sig, 0.85);
};
~gridchime.play;
)
