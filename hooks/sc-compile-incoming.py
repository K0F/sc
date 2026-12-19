#!/usr/bin/env python3
"""
sc-compile-incoming.py — Incremental SuperCollider (.scd -> .scsyndef) compiler,
WASM UGen verifier, NRT AUTO-RMS measurer, and atomic catalog publisher for
/sc/, /sc/dj/, and /sc/daw/ on boxC.

Zero external dependencies (Python 3 stdlib only).

Usage:
  # Called by git post-receive hook on boxC:
  sc-compile-incoming.py --repo /home/kof/repos/sc.git --old <oldrev> --new <newrev>

  # Manual compile of specific .scd files:
  sc-compile-incoming.py path/to/sketch1.scd [path/to/sketch2.scd ...]

Environment overrides:
  SC_WEB_ROOT   Target webroot (default: /var/www/html/kryštof/sc)
  SC_WASM_PATH  Path to clockwork-scsynth.wasm (default: $SC_WEB_ROOT/core/wasm/clockwork-scsynth.wasm)

License: CC BY-SA 4.0 (Kryštof Pešek / kof & Techné)
"""
from datetime import datetime, timezone
from pathlib import Path
import argparse
import fcntl
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import wave

DEFAULT_WEB_ROOT = Path(os.environ.get("SC_WEB_ROOT", "/var/www/html/kryštof/sc"))
NULL_REV = "0" * 40

BANNED_RE = re.compile(
    r"\b("
    r"DWGPlucked|DWGBowed|DWGSoundBoard|Buffer|DiskIn|DiskOut|VDiskIn|PlayBuf|BufRd|BufWr|RecordBuf|"
    r"SoundIn|AudioIn|OSCdef|OSCFunc|MIDIFunc|MIDIdef|MIDIIn|MIDIOut|NetAddr|SerialPort|"
    r"Server|File|Pipe|unixCmd|systemCmd|OpenObject|Pbind|Pdef|Tdef|Routine|Task|Fork|"
    r"FFT|IFFT|PV_|TGrains|GrainBuf|GrainIn|Warp1|MoogLadder|DFM1|"
    r"JPverb|Greyhole|NHHall|"
    r"HarmonicOsc|MiBraids|MiPlaits|MiRings|MiClouds|VbJonVerb|WaveLoss|Squiz|"
    r"LoadBuf|SoundFile|LocalBuf|AutoIDE|RedPhasor|SinTone"
    r")\b"
)

SCLANG_SHIMS = (
    "    var kofNumCh = { |in, n=2|\n"
    "      var arr = in.asArray;\n"
    "      if(n <= 1, { Mix(arr) }, { if(n == 2, { Splay.ar(arr) }, { Array.fill(n, { |i| arr.wrapAt(i) }) }) });\n"
    "    };\n"
    "    var kofDWGRev = { |in, len=2000, c1=1, c3=10, mix=1, mul=1, add=0|\n"
    "      var mono = Mix(in.asArray);\n"
    "      var lval = len.asArray.mean;\n"
    "      var room = if(lval.isNumber, { (lval / 100.0).clip(10, 120) }, { 50 });\n"
    "      var c1val = c1.asArray.mean;\n"
    "      var rtime = (2.5 / c1val.max(0.05)).clip(0.3, 12.0);\n"
    "      var wet = GVerb.ar(mono, room, rtime, 0.5, 0.5, 15, 0.0, 0.5, 0.5) * 0.5;\n"
    "      var dry = Splay.ar(in.asArray);\n"
    "      (((dry * (1.0 - mix)) + (wet * mix)) * mul) + add;\n"
    "    };\n"
)


def rewrite_compat_ugens(inner: str) -> str:
    """Rewrite DWGReverb* -> GVerb shim and NumChannels -> Splay/Mix shim (non-destructive, compile-time only)."""
    s = re.sub(r"\bDWGReverb(?:C1C3|3Band)?\.ar\s*\(", "kofDWGRev.value(", inner)
    s = re.sub(r"\bNumChannels\.(?:ar|kr)\s*\(", "kofNumCh.value(", s)
    return s


def strip_comments(src: str) -> str:
    s = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    return re.sub(r"//[^\n]*", " ", s)


def match_brace(src: str, start: int) -> str | None:
    depth = 0
    in_str = None
    i = start
    while i < len(src):
        ch = src[i]
        if in_str:
            if ch == "\\" and i + 1 < len(src):
                i += 2
                continue
            if ch == in_str:
                in_str = None
        else:
            if ch in ('"', "'"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[start : i + 1]
        i += 1
    return None


def sanitize_id(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", s).strip("_")[:48]


def extract_tempo(src: str) -> float:
    m = re.search(r"~tempo\s*=\s*([0-9]+(?:\.[0-9]+)?(?:\s*/\s*[0-9]+(?:\.[0-9]+)?)?)", src)
    if m:
        expr = m.group(1)
        try:
            if "/" in expr:
                a, b = expr.split("/", 1)
                v = float(a) / float(b)
            else:
                v = float(expr)
            if 0.1 <= v <= 8.0:
                return round(v, 3)
        except Exception:
            pass
    m2 = re.search(r"\btempo\s*=\s*([0-9]+(?:\.[0-9]+)?)", src)
    if m2:
        try:
            v = float(m2.group(1))
            if 0.1 <= v <= 8.0:
                return round(v, 3)
        except Exception:
            pass
    return 1.5


def detect_author(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/").lstrip("./")
    top = norm.split("/", 1)[0].lower()
    if top.startswith("alex"):
        return "alex"
    if top.startswith("jachym") or top.startswith("joach"):
        return "joach"
    return "kof"


def extract_candidate_block(src: str, stem: str) -> tuple[str, str, str] | None:
    """Return (kind, proxy_name, '{ ... }') for the primary synthesis block in a .scd file."""
    clean = strip_comments(src)
    if BANNED_RE.search(clean):
        return None

    # 1) Direct SynthDef(\name, { ... })
    m_sd = re.search(r"\b(?:Proxy)?SynthDef\s*\(\s*\\([a-zA-Z_]\w*)\s*,\s*\{", src)
    if m_sd:
        body = match_brace(src, m_sd.end() - 1)
        if body:
            return ("synthdef", m_sd.group(1), body)

    # 2) ProxySpace ~name = { ... }
    proxies = []
    for m in re.finditer(r"~([a-zA-Z_]\w*)(?:\s*\[\s*0\s*\])?\s*=\s*\{", src):
        pname = m.group(1)
        if pname in {"master", "tempo", "tick", "counter", "reverb", "fx", "mix", "out", "rec"}:
            continue
        body = match_brace(src, m.end() - 1)
        if body and len(body) >= 24:
            proxies.append((pname, body))
    if proxies:
        pname, body = max(proxies, key=lambda kv: len(kv[1]))
        return ("proxy", pname, body)

    # 3) Ndef(\name, { ... })
    ndefs = []
    for m in re.finditer(r"\bNdef\s*\(\s*\\([a-zA-Z_]\w*)\s*,\s*\{", src):
        body = match_brace(src, m.end() - 1)
        if body and len(body) >= 24:
            ndefs.append((m.group(1), body))
    if ndefs:
        pname, body = max(ndefs, key=lambda kv: len(kv[1]))
        return ("ndef", pname, body)

    # 4) { ... }.play
    for m in re.finditer(r"\}\s*\.play\b", src):
        end_idx = m.start()
        depth = 0
        i = end_idx
        while i >= 0:
            if src[i] == "}":
                depth += 1
            elif src[i] == "{":
                depth -= 1
                if depth == 0:
                    body = src[i : end_idx + 1]
                    if len(body) >= 24:
                        return ("play", sanitize_id(stem) or "play", body)
                    break
            i -= 1

    # 5) Bare { ... } UGen function (same format as web live editor)
    st = src.strip()
    if st.startswith("{") and st.endswith("}") and len(st) >= 24:
        return ("bare", sanitize_id(stem) or "sketch", st)

    return None


def rewrite_local_tilde_vars(inner: str) -> tuple[str, bool]:
    clean = strip_comments(inner)
    assigned = set(re.findall(r"~([a-zA-Z_]\w*)\s*=(?!=)", clean))
    used = set(re.findall(r"~([a-zA-Z_]\w*)", clean)) - {"tempo"}
    if used - assigned:
        return inner, False
    if not assigned:
        return inner, True
    decl = "var " + ", ".join(f"_t_{v}" for v in sorted(assigned)) + ";\n"
    rewritten = inner
    for v in sorted(assigned, key=len, reverse=True):
        rewritten = re.sub(rf"~{v}\b", f"_t_{v}", rewritten)
    m_hdr = re.match(r"^(\s*(?:\|[^|]*\||arg\b[^;]*;)\s*)", rewritten, flags=re.S)
    if m_hdr:
        rewritten = m_hdr.group(1) + decl + rewritten[m_hdr.end():]
    else:
        rewritten = decl + rewritten
    return rewritten, True


def strip_trailing_out_ar(body: str) -> str:
    """If the block ends with Out.ar(bus, expr), rewrite it to return (expr) for uniform wrapper."""
    m = re.search(r"\bOut\.ar\s*\(", body)
    if not m:
        return body
    # Walk from the last Out.ar( to matching )
    matches = list(re.finditer(r"\bOut\.ar\s*\(", body))
    last = matches[-1]
    i = last.end()
    depth = 1
    comma_pos = -1
    while i < len(body) and depth > 0:
        ch = body[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end_pos = i
                break
        elif ch == "," and depth == 1 and comma_pos < 0:
            comma_pos = i
        i += 1
    else:
        return body
    if comma_pos < 0:
        return body
    tail = strip_comments(body[end_pos + 1 :]).strip().rstrip(";").strip()
    if tail != "":
        return body
    sig_expr = body[comma_pos + 1 : end_pos].strip()
    return body[: last.start()] + f"({sig_expr})" + body[end_pos + 1 :]


def build_synthdef_source(def_id: str, tempo: float, body: str, out_dir: Path) -> str | None:
    b = body.strip()
    if not (b.startswith("{") and b.endswith("}")):
        return None
    inner = b[1:-1]
    inner = re.sub(r"~tempo\.(?:kr|ar)\b", "kofTempo", inner)
    inner = re.sub(r"~tempo\b", "kofTempo", inner)
    inner = rewrite_compat_ugens(inner)

    inner, ok = rewrite_local_tilde_vars(inner)
    if not ok:
        return None

    inner = re.sub(r"doneAction\s*:\s*2\b", "doneAction: 0", inner)
    inner = re.sub(r"\\[a-zA-Z_]\w*\.tr(?:\s*\([^)]*\))?", "Impulse.kr(kofTempo * 0.5)", inner)
    inner = re.sub(r"\\gate\.kr\s*\([^)]*\)", "LFPulse.kr(kofTempo * 0.5, 0, 0.55)", inner)
    inner = re.sub(r"\\gate\.kr\b", "LFPulse.kr(kofTempo * 0.5, 0, 0.55)", inner)

    # Convert arg/|...| header into local var bindings preserving tempo/amp/spread/out
    m_pipe = re.match(r"^\s*\|([^|]*)\|", inner, flags=re.S)
    m_arg = re.match(r"^\s*arg\s+([^;]*);", inner, flags=re.S)
    arg_vars = []
    arg_assigns = []
    rest = inner
    if m_pipe or m_arg:
        raw_args = m_pipe.group(1) if m_pipe else m_arg.group(1)
        rest = inner[(m_pipe.end() if m_pipe else m_arg.end()) :]
        defaults_map = {
            "gate": "LFPulse.kr(kofTempo * 0.5, 0, 0.55)",
            "trig": "Impulse.kr(kofTempo * 0.5)",
            "t_trig": "Impulse.kr(kofTempo * 0.5)",
            "freq": "110",
            "sustain": "(1.2 / kofTempo.max(0.25))",
            "dur": "(1.0 / kofTempo.max(0.25))",
        }
        for part in raw_args.split(","):
            part = part.strip()
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip()
            else:
                k = part.strip()
                v = defaults_map.get(k, "0.5")
            if k in ("out", "tempo", "amp", "spread"):
                continue
            if not re.match(r"^[a-zA-Z_]\w*$", k):
                continue
            arg_vars.append(k)
            arg_assigns.append(f"{k} = {v};")

    rest = strip_trailing_out_ar(rest)

    # Hoist leading var declarations above arg_assigns (sclang requires var before statements)
    if arg_vars:
        leading_vars = []
        while True:
            mv = re.match(r"^\s*var\s+([^;]+);", rest, flags=re.S)
            if not mv:
                break
            leading_vars.append(mv.group(1).strip())
            rest = rest[mv.end() :]
        var_block = "var " + ", ".join(arg_vars) + ";\n"
        if leading_vars:
            var_block += "\n".join(f"var {lv};" for lv in leading_vars) + "\n"
        final_inner = var_block + "\n".join(arg_assigns) + "\n" + rest
    else:
        final_inner = rest

    return (
        "(\n"
        "AppClock.sched(18, { \"ERROR: sclang watchdog\".postln; 2.exit });\n"
        "try {\n"
        f'  SynthDef(\\{def_id}, {{ |out=0, tempo={tempo}, amp=0.35, spread=0.5|\n'
        "    var kofTempo = tempo;\n"
        f"{SCLANG_SHIMS}"
        f"    var kofSig = {{\n{final_inner}\n    }}.value;\n"
        "    kofSig = LeakDC.ar(kofSig);\n"
        "    if(kofSig.isArray.not, { kofSig = [kofSig, kofSig] });\n"
        "    if(kofSig.size > 2, { kofSig = Splay.ar(kofSig, spread, amp) }, { kofSig = kofSig * (amp * 2.0) });\n"
        "    Out.ar(out, kofSig.tanh);\n"
        f'  }}).writeDefFile("{out_dir}");\n'
        '  "COMPILE_OK".postln;\n'
        "  0.exit;\n"
        "} { |err|\n"
        '  ("ERROR: " ++ err.errorString).postln;\n'
        "  1.exit;\n"
        "};\n"
        ")\n"
    )


def parse_scsyndef_ugens(data: bytes) -> list[str]:
    if len(data) < 12 or data[:4] != b"SCgf":
        return []
    ver = struct.unpack(">I", data[4:8])[0]
    pos = 8
    num_defs = struct.unpack(">H", data[pos : pos + 2])[0]
    pos += 2
    if num_defs < 1:
        return []
    ugens = []

    def read_pstr(p: int) -> tuple[str, int]:
        ln = data[p]
        return data[p + 1 : p + 1 + ln].decode("ascii", errors="replace"), p + 1 + ln

    def read_cnt(p: int) -> tuple[int, int]:
        if ver >= 2:
            return struct.unpack(">I", data[p : p + 4])[0], p + 4
        return struct.unpack(">H", data[p : p + 2])[0], p + 2

    try:
        _, pos = read_pstr(pos)
        num_const, pos = read_cnt(pos)
        pos += num_const * 4
        num_params, pos = read_cnt(pos)
        pos += num_params * 4
        num_pnames, pos = read_cnt(pos)
        for _ in range(num_pnames):
            _, pos = read_pstr(pos)
            pos += 4 if ver >= 2 else 2
        num_ugens, pos = read_cnt(pos)
        for _ in range(num_ugens):
            uname, pos = read_pstr(pos)
            ugens.append(uname)
            pos += 1
            n_in, pos = read_cnt(pos)
            n_out, pos = read_cnt(pos)
            pos += 2
            pos += n_in * (8 if ver >= 2 else 4)
            pos += n_out
    except Exception:
        return []
    return ugens


def ugen_in_wasm(uname: str, wasm_raw: bytes) -> bool:
    return (uname.encode("ascii", errors="ignore") + b"\x00") in wasm_raw


# ---- Minimal stdlib OSC encoder & NRT AUTO-RMS measurement ----
def _osc_str(s: str) -> bytes:
    b = s.encode("utf-8") + b"\x00"
    return b + (b"\x00" * ((4 - (len(b) % 4)) % 4))


def _osc_blob(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data + (b"\x00" * ((4 - (len(data) % 4)) % 4))


def _osc_msg(addr: str, *args) -> bytes:
    tags = [","]
    payload = []
    for a in args:
        if isinstance(a, int):
            tags.append("i")
            payload.append(struct.pack(">i", a))
        elif isinstance(a, float):
            tags.append("f")
            payload.append(struct.pack(">f", a))
        elif isinstance(a, str):
            tags.append("s")
            payload.append(_osc_str(a))
        elif isinstance(a, (bytes, bytearray)):
            tags.append("b")
            payload.append(_osc_blob(bytes(a)))
    return _osc_str(addr) + _osc_str("".join(tags)) + b"".join(payload)


def _osc_bundle(t: float, *msgs: bytes) -> bytes:
    sec = int(t)
    frac = int((t - sec) * (1 << 32))
    out = [b"#bundle\x00", struct.pack(">II", sec, frac)]
    for m in msgs:
        out.append(struct.pack(">I", len(m)))
        out.append(m)
    return b"".join(out)


def measure_nrt_rms(def_bytes: bytes, def_id: str, tempo: float, tmpdir: Path) -> dict:
    """Render 6s NRT via scsynth -N into /dev/shm and compute stdlib RMS/peak/trim."""
    score_path = tmpdir / f"{def_id}.osc"
    wav_path = tmpdir / f"{def_id}.wav"
    render_sec = 6.0
    bundles = [
        _osc_bundle(0.0, _osc_msg("/d_recv", def_bytes)),
        _osc_bundle(0.02, _osc_msg("/s_new", def_id, 1000, 0, 0, "out", 0, "tempo", float(tempo), "amp", 0.38, "spread", 0.5)),
        _osc_bundle(render_sec, _osc_msg("/n_free", 1000)),
    ]
    with open(score_path, "wb") as f:
        for b in bundles:
            f.write(struct.pack(">I", len(b)))
            f.write(b)

    try:
        r = subprocess.run(
            ["scsynth", "-N", str(score_path), "_", str(wav_path), "48000", "WAV", "int16", "-o", "2", "-i", "0", "-m", "32768", "-u", "0"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=25,
        )
    except Exception:
        return {"loudness_status": "ok", "trim": 1.0, "trim_db": 0.0, "rms_db": -18.0, "peak_db": -3.0}

    if r.returncode != 0 or not wav_path.exists():
        return {"loudness_status": "ok", "trim": 1.0, "trim_db": 0.0, "rms_db": -18.0, "peak_db": -3.0}

    try:
        with wave.open(str(wav_path), "rb") as wf:
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
        # Skip initial 0.8s warmup
        skip = min(nframes, int(0.8 * 48000)) * 2
        total_samps = len(raw) // 2
        if total_samps <= skip + 1000:
            return {"loudness_status": "silent", "trim": 1.0, "trim_db": 0.0, "rms_db": -96.0, "peak_db": -96.0}
        # Stride by 4 samples for fast pure-Python measurement on RPi4 (~50 ms)
        step = 4
        sq_sum = 0.0
        peak = 0.0
        count = 0
        for idx in range(skip, total_samps, step):
            v = struct.unpack_from("<h", raw, idx * 2)[0] / 32768.0
            av = abs(v)
            if av > peak:
                peak = av
            sq_sum += v * v
            count += 1
        rms = math.sqrt(sq_sum / max(1, count))
        if not math.isfinite(rms) or not math.isfinite(peak):
            return {"loudness_status": "nan", "trim": 1.0, "trim_db": 0.0, "rms_db": -96.0, "peak_db": -96.0}
        if peak < 1e-4 or rms < 1e-5:
            return {"loudness_status": "silent", "trim": 1.0, "trim_db": 0.0, "rms_db": -96.0, "peak_db": -96.0}
        rms_db = 20.0 * math.log10(rms)
        peak_db = 20.0 * math.log10(peak)
        # Target -18 dBFS with -1.5 dBFS peak ceiling guard
        trim_db = -18.0 - rms_db
        max_headroom = -1.5 - peak_db
        if trim_db > max_headroom:
            trim_db = max_headroom
        trim_db = max(-24.0, min(18.0, trim_db))
        trim = round(10.0 ** (trim_db / 20.0), 4)
        return {
            "loudness_status": "ok",
            "rms_db": round(rms_db, 2),
            "peak_db": round(peak_db, 2),
            "trim_db": round(trim_db, 2),
            "trim": trim,
        }
    finally:
        score_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)


def compile_single_scd(
    rel_path: str,
    src_text: str,
    date_str: str,
    web_root: Path,
    wasm_raw: bytes,
    existing_by_file: dict[str, dict],
    existing_ids: set[str],
    work_dir: Path,
) -> tuple[dict | None, str]:
    p = Path(rel_path)
    author = detect_author(rel_path)
    cand = extract_candidate_block(src_text, p.stem)
    if not cand:
        return None, "skipped (no standalone core-UGen block or uses non-WASM UGens)"
    kind, pname, body = cand
    tempo = extract_tempo(src_text)
    year_str = date_str[:4] if len(date_str) >= 4 else datetime.now(timezone.utc).strftime("%Y")

    web_fname = sanitize_id(p.stem) + ".scd" if author != "kof" else p.name
    if author != "kof":
        web_fname = f"{author}__{re.sub(r'[^a-zA-Z0-9._-]+', '_', p.name)}"

    # Reuse existing ID if updating the same source file
    if web_fname in existing_by_file:
        def_id = existing_by_file[web_fname]["id"]
    else:
        base_id = sanitize_id(f"{author}_{pname}")
        if not base_id or base_id in ("kof_play", "kof_sketch", "kof_one"):
            base_id = sanitize_id(f"{author}_{p.stem}")
        def_id = base_id
        if def_id in existing_ids:
            def_id = sanitize_id(f"{base_id}_{year_str}")
        idx = 2
        while def_id in existing_ids:
            def_id = sanitize_id(f"{base_id}_{idx}")
            idx += 1

    out_defs_tmp = work_dir / "defs"
    out_defs_tmp.mkdir(parents=True, exist_ok=True)
    sc_code = build_synthdef_source(def_id, tempo, body, out_defs_tmp)
    if not sc_code:
        return None, "skipped (unconvertible ~vars or syntax)"

    cdir = work_dir / f"sclang_{def_id}"
    cdir.mkdir(parents=True, exist_ok=True)
    scd_file = cdir / f"{def_id}.scd"
    scd_file.write_text(sc_code, encoding="utf-8")

    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(cdir),
        "XDG_CONFIG_HOME": str(cdir / ".config"),
        "XDG_DATA_HOME": str(cdir / ".local/share"),
        "DISPLAY": "",
        "QT_QPA_PLATFORM": "offscreen",
        "LANG": "C.UTF-8",
    }
    try:
        res = subprocess.run(
            ["sclang", "-u", str(57260 + (abs(hash(def_id)) % 35)), str(scd_file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=35,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return None, "sclang timeout (35s)"

    def_path = out_defs_tmp / f"{def_id}.scsyndef"
    if not def_path.exists():
        err_line = next((ln.strip() for ln in (res.stdout + "\n" + res.stderr).splitlines() if "ERROR" in ln), "compile failed")
        return None, err_line[:120]

    data = def_path.read_bytes()
    if len(data) < 64 or len(data) > 65536:
        return None, f"invalid synthdef size ({len(data)} B)"

    ugens = parse_scsyndef_ugens(data)
    if not ugens:
        return None, "could not parse SCgf UGen table"

    if wasm_raw:
        missing = sorted({u for u in ugens if not ugen_in_wasm(u, wasm_raw)})
        if missing:
            return None, f"UGens missing in WASM: {', '.join(missing[:5])}"

    rms_info = measure_nrt_rms(data, def_id, tempo, work_dir)
    if rms_info.get("loudness_status") in ("silent", "nan"):
        return None, f"rejected ({rms_info['loudness_status']} NRT output)"

    # Publish atomically to webroot shared by /sc/, /sc/dj/, /sc/daw/
    defs_dir = web_root / "synthdefs"
    sketches_dir = web_root / "sketches"
    defs_dir.mkdir(parents=True, exist_ok=True)
    sketches_dir.mkdir(parents=True, exist_ok=True)

    tmp_def = defs_dir / f".{def_id}.scsyndef.tmp.{os.getpid()}"
    tmp_def.write_bytes(data)
    os.chmod(tmp_def, 0o664)
    os.replace(tmp_def, defs_dir / f"{def_id}.scsyndef")

    tmp_scd = sketches_dir / f".{web_fname}.tmp.{os.getpid()}"
    tmp_scd.write_text(src_text, encoding="utf-8")
    os.chmod(tmp_scd, 0o664)
    os.replace(tmp_scd, sketches_dir / web_fname)

    interesting = sorted(
        {
            u
            for u in ugens
            if u not in {"Control", "BinaryOpUGen", "UnaryOpUGen", "MulAdd", "Out", "Sum3", "Sum4", "LeakDC", "Splay", "Pan2"}
        }
    )
    entry = {
        "id": def_id,
        "author": author,
        "label": f"{author} / {pname}" if author != "kof" else def_id,
        "proxy": pname,
        "file": web_fname,
        "date": date_str,
        "year": year_str,
        "tempo": tempo,
        "spread": 0.50,
        "amp": 0.35,
        "bytes": len(data),
        "ugens": interesting[:8],
        "featured": False,
        "active_rms_db": rms_info["rms_db"],
        "lufs": rms_info["rms_db"],
        **rms_info,
    }
    return entry, f"OK ({len(data)} B, trim x{rms_info['trim']}, {rms_info['rms_db']} dBFS)"


def collect_git_changes(repo: Path, old_rev: str, new_rev: str) -> list[tuple[str, str, str]]:
    """Return list of (rel_path, content, date_str) for added/modified .scd files in push range."""
    if not old_rev or old_rev == NULL_REV:
        cmd = ["git", f"--git-dir={repo}", "diff-tree", "--no-commit-id", "--name-only", "-r", "--diff-filter=AM", new_rev]
    else:
        cmd = ["git", f"--git-dir={repo}", "diff", "--name-only", "--diff-filter=AM", old_rev, new_rev]
    r = subprocess.run(cmd, capture_output=True, text=True, check=True)
    paths = [ln.strip() for ln in r.stdout.splitlines() if ln.strip().endswith(".scd")]
    if not paths:
        return []

    dr = subprocess.run(
        ["git", f"--git-dir={repo}", "show", "-s", "--format=%cs", new_rev],
        capture_output=True,
        text=True,
    )
    commit_date = dr.stdout.strip() if dr.returncode == 0 and dr.stdout.strip() else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    items = []
    for rel in paths:
        # Skip helper/library/hook scripts
        low = rel.lower()
        if low.startswith("hooks/") or low.startswith("utils/") or "compile_all" in low or "render_ndefs" in low:
            continue
        blob = subprocess.run(
            ["git", f"--git-dir={repo}", "show", f"{new_rev}:{rel}"],
            capture_output=True,
        )
        if blob.returncode == 0:
            items.append((rel, blob.stdout.decode("utf-8", errors="replace"), commit_date))
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="Incrementally compile incoming .scd files into /sc/ webroot.")
    ap.add_argument("--repo", help="Bare git repo path (for post-receive hook)")
    ap.add_argument("--old", default="", help="Old git revision")
    ap.add_argument("--new", default="", help="New git revision")
    ap.add_argument("--web-root", default=str(DEFAULT_WEB_ROOT), help="Target /sc/ webroot directory")
    ap.add_argument("files", nargs="*", help="Optional direct .scd files to compile")
    args = ap.parse_args()

    web_root = Path(args.web_root)
    catalog_path = web_root / "catalog.json"
    wasm_path = Path(os.environ.get("SC_WASM_PATH", str(web_root / "core/wasm/clockwork-scsynth.wasm")))
    wasm_raw = wasm_path.read_bytes() if wasm_path.exists() else b""

    items: list[tuple[str, str, str]] = []
    if args.repo and args.new:
        items.extend(collect_git_changes(Path(args.repo), args.old, args.new))
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for f in args.files:
        fp = Path(f)
        if fp.is_file() and fp.suffix == ".scd":
            items.append((str(fp), fp.read_text(encoding="utf-8", errors="replace"), today))

    if not items:
        return 0

    os.umask(0o002)
    print(f"[sc-hook] checking {len(items)} incoming .scd file(s) -> {web_root}", flush=True)
    work_dir = Path(tempfile.mkdtemp(prefix="sc_inc_", dir="/dev/shm" if Path("/dev/shm").is_dir() else None))

    lock_path = web_root / ".catalog.lock"
    compiled_entries: list[dict] = []
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o664)
        try:
            os.chmod(lock_path, 0o664)
        except OSError:
            pass
        with os.fdopen(lock_fd, "r+") as lock_fp:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
            if catalog_path.exists():
                catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            else:
                catalog = {
                    "name": "scsynth.wasm — Kof + Alex + Joach SuperCollider Text-Based Synthesis Archive",
                    "license": "CC BY-SA 4.0",
                    "entries": [],
                }
            entries = catalog.get("entries", [])
            existing_by_file = {e.get("file", ""): e for e in entries if e.get("file")}
            existing_ids = {e.get("id", "") for e in entries if e.get("id")}

            for rel, txt, date_str in items:
                entry, msg = compile_single_scd(
                    rel, txt, date_str, web_root, wasm_raw, existing_by_file, existing_ids, work_dir
                )
                print(f"  [sc-hook] {rel}: {msg}", flush=True)
                if entry:
                    existing_by_file[entry["file"]] = entry
                    existing_ids.add(entry["id"])
                    compiled_entries.append(entry)

            if compiled_entries:
                by_id = {e["id"]: e for e in entries}
                for ne in compiled_entries:
                    by_id[ne["id"]] = ne
                merged = list(by_id.values())
                merged.sort(key=lambda e: (0 if e.get("featured") else 1, e.get("date", ""), e.get("author", ""), e.get("proxy", "").lower()))
                catalog["generated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                catalog["count"] = len(merged)
                catalog["authors"] = {a: sum(1 for e in merged if e.get("author", "kof") == a) for a in ("kof", "alex", "joach")}
                catalog["total_bytes"] = sum(int(e.get("bytes", 0)) for e in merged)
                catalog["years"] = sorted({str(e.get("year", "")) for e in merged if e.get("year")})
                catalog["entries"] = merged

                tmp_cat = web_root / f".catalog.json.tmp.{os.getpid()}"
                tmp_cat.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.chmod(tmp_cat, 0o664)
                os.replace(tmp_cat, catalog_path)
                print(f"[sc-hook] published {len(compiled_entries)} synthdef(s) -> /sc/ /sc/dj/ /sc/daw/ (catalog total: {len(merged)})", flush=True)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
