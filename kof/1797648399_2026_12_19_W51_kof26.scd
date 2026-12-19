

p.push();

// harshPerlin synth ///////////////////////////////////////

(
~harshPerlin.ar(2);
~harshPerlin.quant=4;
~harshPerlin.fadeTime=2;
~harshPerlin={
  var mod = Duty.kr([4,16,36]/~tempo,0,Dseq([1,2,1.5,1.33333],inf));
  var freq = 110*([1,5,8]/12+1**2)/mod;
  var sig = LFSaw.ar([freq,~tempo,~tempo/36]);
  sig = Perlin3.ar(sig[0].cos+1*2pi,sig[1].sin+1*2pi,sig[2].sin*2pi**2/8);
  Splay.ar(sig,0.75,0.5);
};
~harshPerlin.play;
);
~harshPerlin.stop(4);
~harshPerlin.clear;
~harshPerlin.pause;
~harshPerlin.resume;
