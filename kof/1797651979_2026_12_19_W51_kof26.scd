


p.push();
// ramp synth ///////////////////////////////////////

(
~ramps.ar(2);
~ramps.quant=4;
~ramps.fadeTime=2;
~ramps={
  var freq = LFSaw.ar(~tempo*4/[1,2,3,4])**3;
  var sig = SinOsc.ar(freq.range(44,440*([1,5,8,11]/12+1**3)),mul:0.33) * CombN.ar(LFPulse.ar(1/[1,2,3,4]),1/~tempo,1/~tempo,~tempo);
  sig = GVerb.ar(sig)/16+sig;//CombL.ar(LeakDC.ar(sig),4/freq+0.01,2/freq+0.01,0.3);
  Splay.ar(sig,0.95,0.25);
};
~ramps.play;
);
~ramps.stop(4);
~ramps.clear;
~ramps.pause;
~ramps.resume;
