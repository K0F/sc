

p.push();

// harshPerlin synth ///////////////////////////////////////

(
~harshPerlin.ar(2);
~harshPerlin.quant=4;
~harshPerlin.fadeTime=2;
~harshPerlin={
  var sig = LFSaw.ar([50,~tempo,~tempo/36]);
  sig = Perlin3.ar(sig[0].cos*2pi,sig[1].sin*2pi,sig[2]**2/8);
  Splay.ar(sig,0.5,0.25);
};
~harshPerlin.play;
);
~harshPerlin.stop(4);
~harshPerlin.clear;
~harshPerlin.pause;
~harshPerlin.resume;
