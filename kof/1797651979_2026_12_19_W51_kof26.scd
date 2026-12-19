


p.push();
// ramp synth ///////////////////////////////////////

(
~ramp.ar(2);
~ramp.quant=4;
~ramp.fadeTime=2;
~ramp={
  var freq = LFSaw.ar(~tempo/4)**3;
  var sig = SinOsc.ar(freq.range(55,550),mul:0.33);
  Splay.ar(sig,0.5,0.25);
};
~ramp.play;
);
~ramp.stop(4);
~ramp.clear;
~ramp.pause;
~ramp.resume;
