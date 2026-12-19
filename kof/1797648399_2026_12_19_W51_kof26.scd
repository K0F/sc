

p.push();

// harshPerlin synth ///////////////////////////////////////

(
~harshPerlin.ar(2);
~harshPerlin.quant=4;
~harshPerlin.fadeTime=2;
~harshPerlin={
  var base = 110;
  var oct = Duty.kr([1,2,3,4]*4/~tempo,0,Dseq([2,3,4,5],inf));
  var freq = base*([1,5,8]/12+1**oct);
  var sig = LFSaw.ar([freq/36,~tempo*4,~tempo/36]);
  sig = Perlin3.ar(sig[0].cos+1*2pi,sig[1].sin+1*2pi,sig[2].sin*2pi**2/8);
  sig = LeakDC.ar(sig);
  sig = SinOsc.ar(sig.range(freq/2,freq*2),mul:0.5);
  //sig = OnePole.ar(sig,freq,0.2);
  sig = CombL.ar(sig,2/freq,1/freq,1)/36+sig;
  Splay.ar(sig,0.75,0.5);
};
~harshPerlin.play;
);
~harshPerlin.stop(4);
~harshPerlin.clear;
~harshPerlin.pause;
~harshPerlin.resume;
